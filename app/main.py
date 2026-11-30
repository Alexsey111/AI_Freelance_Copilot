"""Точка входа FastAPI-приложения (модульный монолит, ТЗ §3.1).

Собирается фабрикой create_app(), поэтому тесты поднимают приложение с in-memory БД
и mock-провайдером, не трогая рабочую базу и не тратя деньги.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.router import api_v1
from app.api.schemas.common import ErrorResponse
from app.config import Settings, get_settings
from app.domain.actor import actor_scope, role_at_least
from app.domain.models.analysis import AnalysisResult
from app.domain.run_context import RUN_HEADER, run_scope
from app.domain.services.audit_service import AuditService
from app.domain.services.auth_service import AuthService
from app.infrastructure.database.database import Database
from app.infrastructure.database.migrate import apply_migrations
from app.infrastructure.database.repositories import (
    AuditRepository,
    AuthRepository,
    ProfileRepository,
    UserRepository,
)
from app.infrastructure.llm.factory import build_llm_provider

# Ровно эти пути доступны без входа. Всё остальное, включая /docs в рабочей установке,
# закрыто middleware: новый роут по умолчанию закрыт, а не открыт.
PUBLIC_PATHS = {
    "/",
    "/api/v1/health",
    "/api/v1/auth/login",
}
DOCS_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _unauthorized(detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content=ErrorResponse(detail=detail, code="unauthorized").model_dump(),
        headers={"WWW-Authenticate": "Bearer"},
    )


def _forbidden(detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content=ErrorResponse(detail=detail, code="forbidden").model_dump(),
    )


def _role_violation(method: str, path: str, role: str) -> JSONResponse | None:
    """Права по методу и разделу — одно место, а не флаг в каждом обработчике.

    Чтение — всем вошедшим; изменения — менеджеру; пользователи, ключи и правила —
    только администратору. Новый изменяющий роут закрыт по умолчанию.
    """
    if method in {"GET", "HEAD", "OPTIONS"} or path.startswith("/api/v1/auth/"):
        return None
    admin_only = path.startswith(("/api/v1/users", "/api/v1/api-keys")) or path.startswith(
        "/api/v1/settings"
    )
    if admin_only:
        if role != "admin":
            return _forbidden("Раздел доступен только администратору")
        return None
    if not role_at_least(role, "manager"):
        return _forbidden("Изменения доступны менеджеру и администратору")
    return None


def create_app(settings: Settings | None = None, llm_provider=None) -> FastAPI:
    settings = settings or get_settings()
    _configure_logging(settings.log_level)

    database = Database(settings.database_url, echo=settings.db_echo)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database.create_all()
        # Миграции применяются сами при запуске: иначе новая версия программы открывает
        # старую базу без новых колонок и падает на первом же запросе. Для окна на Windows
        # это обязательное поведение — пользователь не должен помнить про команду в терминале.
        apply_migrations(database.url)
        with database.session() as session:
            ProfileRepository(session).ensure_default()
            AuthService(
                UserRepository(session),
                AuthRepository(session),
                settings,
                audit=AuditService(AuditRepository(session)),
            ).bootstrap()
        yield
        database.dispose()

    app = FastAPI(
        lifespan=lifespan,
        title=settings.app_name,
        version="0.1.0 (MVP)",
        description=(
            "MVP ядра системы автоматизации фриланса: заказы, ИИ-анализ соответствия профилю, "
            "ручная проверка сомнительных результатов, аудит. Реальные площадки и автоматическая "
            "отправка откликов в MVP не подключены (ТЗ §22), но интерфейсы OrderSource / LLMProvider "
            "/ ActionExecutor заложены под будущие этапы."
        ),
        # В рабочей установке документация закрыта: схема API — карта системы для атакующего.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        """Проверка входа до роутов.

        Токен человека — `Authorization: Bearer <token>`, ключ машины — `X-Api-Key`.
        Публичны только `/health` и `/auth/login`; всё остальное без действующего
        токена получает 401, а не «пустой список заказов».
        """
        path = request.url.path
        public = path in PUBLIC_PATHS or (not settings.is_production and path in DOCS_PATHS)
        if request.method == "OPTIONS" or public:
            return await call_next(request)

        header = request.headers.get("authorization") or ""
        token = header.split(" ", 1)[1].strip() if header.lower().startswith("bearer ") else ""
        api_key = (request.headers.get("x-api-key") or "").strip()
        if not token and not api_key:
            return _unauthorized("Требуется вход: Authorization: Bearer <токен> или X-Api-Key")
        if token and api_key:
            return _unauthorized("Передайте что-то одно: токен входа или ключ машины")

        with database.session() as session:
            service = AuthService(
                UserRepository(session),
                AuthRepository(session),
                settings,
                audit=AuditService(AuditRepository(session)),
            )
            principal = (
                service.authenticate_session(token)
                if token
                else service.authenticate_api_key(api_key)
            )
        if principal is None:
            return _unauthorized("Неверный или просроченный токен")

        request.state.principal = principal
        denied = _role_violation(request.method, path, principal.role)
        if denied:
            return denied
        with actor_scope(principal):
            return await call_next(request)

    @app.middleware("http")
    async def run_scope_middleware(request: Request, call_next):
        """Прогон задаётся заголовком `X-Run-Id` и действует весь запрос.

        Так скрипт прогона не проходит через бизнес-логику: он создаёт прогон
        (`POST /api/v1/runs`) и дальше просто передаёт его номер в заголовке.
        Запрос без заголовка пишет решения с `run_id = NULL` --- это допустимо
        (ручной разбор одиночного заказа), и это видно в отчёте.
        """
        raw = request.headers.get(RUN_HEADER)
        run_id: int | None = None
        if raw:
            try:
                run_id = int(raw)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content=ErrorResponse(
                        detail=f"Заголовок {RUN_HEADER} должен быть числом", code="bad_run_id"
                    ).model_dump(),
                )
        with run_scope(run_id):
            return await call_next(request)

    # CORS добавляется последним, то есть работает до проверки входа: иначе браузер
    # не увидит текст 401 (ответ без CORS-заголовков он скрывает), а preflight OPTIONS
    # будет требовать токен. `null` в списке — локальное окно Electron (file://).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["Authorization", "X-Api-Key", "Content-Type", "X-Run-Id"],
        max_age=600,
    )

    # Схемы создаём сразу: SQLite-файл нужен и без запуска сервера (CLI-проверки, скрипты).
    database.create_all()
    app.state.database = database
    app.state.settings = settings
    app.state.llm_provider = llm_provider or build_llm_provider(settings)

    app.include_router(api_v1)

    @app.get("/", include_in_schema=False)
    def root() -> dict:
        return {
            "app": settings.app_name,
            "docs": None if settings.is_production else "/docs",
            "api": "/api/v1",
            "provider": getattr(app.state.llm_provider, "name", "unknown"),
        }

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):  # pragma: no cover
        logging.getLogger(__name__).exception("Необработанная ошибка: %s", exc)
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(detail=f"Внутренняя ошибка: {type(exc).__name__}", code="internal_error").model_dump(),
        )

    return app


app = create_app()


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)


__all__ = ["app", "create_app", "AnalysisResult"]
