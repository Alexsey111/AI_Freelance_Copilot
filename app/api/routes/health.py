"""Состояние системы и активный профиль (нужны UI и приёмке)."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.dependencies import get_app_settings, get_llm_provider, get_session
from app.api.schemas.audit import HealthOut, ProviderOut
from app.api.schemas.profiles import ProfileOut, ProfileSkillsUpdate, ProfileUpdate
from app.config import Settings
from app.infrastructure.database.repositories import ProfileRepository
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


@router.get("/profiles", response_model=list[ProfileOut], summary="Профили исполнителя")
def list_profiles(session=Depends(get_session)):
    repository = ProfileRepository(session)
    repository.ensure_default()
    return [ProfileOut(**asdict(profile)) for profile in repository.list()]


@router.get("/profiles/active", response_model=ProfileOut, summary="Активный профиль")
def active_profile(session=Depends(get_session)):
    repository = ProfileRepository(session)
    profile = repository.get_active() or repository.ensure_default()
    return ProfileOut(**asdict(profile))


@router.patch(
    "/profiles/{profile_id}",
    response_model=ProfileOut,
    summary="Изменить профиль исполнителя",
    description="Навыки, опыт, портфолио и условия работы — то, по чему система отбирает заказы.",
)
def update_profile(profile_id: int, payload: ProfileUpdate, session=Depends(get_session)):
    repository = ProfileRepository(session)
    if repository.get(profile_id) is None:
        raise HTTPException(status_code=404, detail=f"Профиль #{profile_id} не найден")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Не передано ни одного поля для изменения")
    if "skills" in changes and changes["skills"] is not None and not changes["skills"]:
        raise HTTPException(status_code=422, detail="Список навыков не может быть пустым")
    updated = repository.update_profile(profile_id, changes)
    session.commit()
    return ProfileOut(**asdict(updated))


@router.post(
    "/profiles/{profile_id}/skills",
    response_model=ProfileOut,
    summary="Обновить навыки профиля",
    description="Нужно, чтобы показать на защите, как меняется match score при смене профиля.",
)
def update_skills(profile_id: int, payload: ProfileSkillsUpdate, session=Depends(get_session)):
    repository = ProfileRepository(session)
    profile = repository.get(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Профиль #{profile_id} не найден")
    updated = repository.update_skills(profile_id, payload.skills)
    return ProfileOut(**asdict(updated))
