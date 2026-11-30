"""Профили исполнителя. Закрыты входом: это данные о человеке, а не публичная справка."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException

from app.api.auth_deps import require_manager
from app.api.dependencies import get_session
from app.api.schemas.profiles import ProfileOut, ProfileSkillsUpdate, ProfileUpdate
from app.domain.actor import Principal
from app.infrastructure.database.repositories import ProfileRepository

router = APIRouter(tags=["profiles"])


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
def update_profile(
    profile_id: int,
    payload: ProfileUpdate,
    session=Depends(get_session),
    principal: Principal = Depends(require_manager),
):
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
def update_skills(
    profile_id: int,
    payload: ProfileSkillsUpdate,
    session=Depends(get_session),
    principal: Principal = Depends(require_manager),
):
    repository = ProfileRepository(session)
    profile = repository.get(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Профиль #{profile_id} не найден")
    updated = repository.update_skills(profile_id, payload.skills)
    return ProfileOut(**asdict(updated))
