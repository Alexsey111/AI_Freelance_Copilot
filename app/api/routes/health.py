"""Состояние системы — единственный публичный маршрут, кроме входа.

Этап 2 добавил к «жив ли сервис» состояние данных: какая версия схемы применена,
не упала ли последняя миграция, когда снимался последний бэкап, сколько занимает
база и сколько свободно на диске. Без этого «ok» означает только то, что процесс
отвечает на запросы.
"""

from __future__ import annotations

import shutil

from fastapi import APIRouter, Depends, Request
from sqlalchemy import text

from app.api.dependencies import get_app_settings, get_llm_provider, get_session
from app.api.schemas.audit import HealthOut, ProviderOut
from app.config import Settings
from app.infrastructure.database.backup import backup_status
from app.infrastructure.database.migrate import last_migration_status, sqlite_file_of
from app.infrastructure.llm.base import PROMPT_VERSION
from app.infrastructure.secrets import llm_api_key_source

router = APIRouter(tags=["system"])


def _schema_version(session) -> tuple[str | None, str | None]:
    """Последняя применённая миграция. Ошибку чтения отдаём текстом, а не молчим."""
    try:
        row = session.execute(
            text("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1")
        ).first()
    except Exception as exc:  # noqa: BLE001 - состояние схемы важнее трассировки
        return None, f"не удалось прочитать schema_version: {exc.__class__.__name__}"
    return (row[0] if row else None), None


def _disk_state(db_path) -> tuple[int | None, int | None]:
    """Размер файла базы и свободное место рядом с ним."""
    if db_path is None or not db_path.exists():
        return None, None
    size = db_path.stat().st_size
    try:
        free = shutil.disk_usage(db_path.parent).free
    except OSError:  # pragma: no cover - экзотическая файловая система
        free = None
    return size, free


@router.get("/health", response_model=HealthOut, summary="Проверка живости")
def health(
    request: Request,
    session=Depends(get_session),
    settings: Settings = Depends(get_app_settings),
):
    provider = get_llm_provider(request)
    name = getattr(provider, "name", "unknown")
    is_live = name != "mock"

    db_path = sqlite_file_of(settings.database_url)
    schema_version, schema_error = _schema_version(session)
    migration = last_migration_status()
    size_bytes, free_bytes = _disk_state(db_path)
    backups = backup_status(db_path)

    return HealthOut(
        status="ok",
        app_env=settings.app_env,
        database="sqlite" if settings.database_url.startswith("sqlite") else "external",
        api_version="v1",
        schema_version=schema_version,
        migration_error=migration.get("error") or schema_error,
        last_migration_snapshot=migration.get("snapshot"),
        database_size_bytes=size_bytes,
        disk_free_bytes=free_bytes,
        backup_count=backups.get("count", 0),
        last_backup_at=backups.get("last"),
        last_backup_age_hours=backups.get("last_age_hours"),
        provider=ProviderOut(
            name=name,
            model=getattr(provider, "model", "unknown"),
            prompt_version=getattr(provider, "prompt_version", PROMPT_VERSION),
            is_live=is_live,
            warning=(
                "Активен реальный LLM-провайдер: запуск анализа тратит деньги."
                if is_live
                else "Активен mock-провайдер: сеть и деньги не используются."
            ),
            hint=(
                "Анализ пойдёт в сеть и потратит деньги провайдера."
                if is_live
                else (
                    "Это безопасный режим по умолчанию (так работают тесты и демонстрация). "
                    "Чтобы включить реальную модель, задайте LLM_PROVIDER=openai в .env и ПЕРЕЗАПУСТИТЕ "
                    "backend: настройки читаются один раз при старте, работающий сервер смену "
                    "переменных окружения не видит."
                )
            ),
            api_key_source=llm_api_key_source(settings),
        ),
    )
