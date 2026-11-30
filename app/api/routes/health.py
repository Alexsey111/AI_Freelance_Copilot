"""Состояние системы — единственный публичный маршрут, кроме входа."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.api.dependencies import get_app_settings, get_llm_provider, get_session
from app.api.schemas.audit import HealthOut, ProviderOut
from app.config import Settings
from app.infrastructure.llm.base import PROMPT_VERSION
from app.infrastructure.secrets import llm_api_key_source

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthOut, summary="Проверка живости")
def health(
    request: Request,
    session=Depends(get_session),
    settings: Settings = Depends(get_app_settings),
):
    provider = get_llm_provider(request)
    name = getattr(provider, "name", "unknown")
    is_live = name != "mock"
    return HealthOut(
        status="ok",
        app_env=settings.app_env,
        database="sqlite" if settings.database_url.startswith("sqlite") else "external",
        api_version="v1",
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
