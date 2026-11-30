"""Пользователи и роли. Только администратор: остальным видно лишь себя (`/auth/me`)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.auth_deps import require_admin
from app.api.dependencies import get_auth_service
from app.api.routes.auth import user_out
from app.api.schemas.auth import (
    PasswordResetIn,
    PasswordResetOut,
    UserCreatedOut,
    UserCreateIn,
    UserOut,
    UserUpdateIn,
)
from app.domain.actor import Principal
from app.domain.models.audit import AuditStatus
from app.domain.services.auth_service import (
    AuthError,
    AuthService,
    LastAdminError,
    RoleError,
    UserConflict,
)

router = APIRouter(
    prefix="/users",
    tags=["users"],
    dependencies=[Depends(require_admin)],
)


@router.get("", response_model=list[UserOut], summary="Список пользователей")
def list_users(service: AuthService = Depends(get_auth_service)) -> list[UserOut]:
    return [user_out(user) for user in service.users.list()]


@router.post(
    "",
    response_model=UserCreatedOut,
    status_code=status.HTTP_201_CREATED,
    summary="Завести пользователя",
    description="Пароль не передан — система выдаст его и покажет один раз в ответе.",
)
def create_user(
    payload: UserCreateIn,
    service: AuthService = Depends(get_auth_service),
    principal: Principal = Depends(require_admin),
) -> UserCreatedOut:
    try:
        user, issued = service.create_user(
            username=payload.username,
            role=payload.role,
            password=payload.password,
            display_name=payload.display_name,
        )
    except UserConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RoleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    service.audit.record(
        "user.create",
        output_payload={"user_id": user.id, "role": user.role},
        user_id=principal.user_id,
        actor=principal.username,
    )
    return UserCreatedOut(user=user_out(user), generated_password=issued if not payload.password else None)


@router.patch("/{user_id}", response_model=UserOut, summary="Роль, активность, имя")
def update_user(
    user_id: int,
    payload: UserUpdateIn,
    service: AuthService = Depends(get_auth_service),
    principal: Principal = Depends(require_admin),
) -> UserOut:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Не передано ни одного поля для изменения")
    try:
        user = service.update_user(user_id, **changes)
    except LastAdminError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RoleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    service.audit.record(
        "user.update",
        input_payload=changes,
        output_payload={"user_id": user.id, "role": user.role, "is_active": user.is_active},
        user_id=principal.user_id,
        actor=principal.username,
    )
    return user_out(user)


@router.post(
    "/{user_id}/password",
    response_model=PasswordResetOut,
    summary="Сменить пароль (локально, без почты)",
    description="Все живые сессии пользователя отзываются: смена пароля должна выкидывать чужие входы.",
)
def reset_password(
    user_id: int,
    payload: PasswordResetIn,
    service: AuthService = Depends(get_auth_service),
    principal: Principal = Depends(require_admin),
) -> PasswordResetOut:
    try:
        user, issued, revoked = service.reset_password(user_id, payload.password)
    except AuthError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    service.audit.record(
        "user.password_reset",
        output_payload={"user_id": user.id, "revoked_sessions": revoked},
        status=AuditStatus.SUCCESS.value,
        user_id=principal.user_id,
        actor=principal.username,
    )
    return PasswordResetOut(
        user=user_out(user),
        generated_password=issued if not payload.password else None,
        revoked_sessions=revoked,
    )
