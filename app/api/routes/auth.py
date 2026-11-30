"""Вход и выход (этап 1). Единственные публичные маршруты — `/auth/login` и `/health`."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.auth_deps import get_principal
from app.api.dependencies import get_auth_service
from app.api.schemas.auth import LoginIn, MeOut, TokenOut, UserOut
from app.domain.actor import Principal
from app.domain.models.audit import AuditStatus
from app.domain.services.audit_service import AuditTimer
from app.domain.services.auth_service import AuthService, LoginFailed

router = APIRouter(prefix="/auth", tags=["auth"])


def user_out(user) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        is_active=bool(user.is_active),
        last_login_at=user.last_login_at,
        created_at=user.created_at,
    )


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header.split(" ", 1)[1].strip() or None
    return None


@router.post("/login", response_model=TokenOut, summary="Вход по логину и паролю")
def login(payload: LoginIn, service: AuthService = Depends(get_auth_service)) -> TokenOut:
    timer = AuditTimer.start()
    try:
        issued = service.login(payload.username, payload.password)
    except LoginFailed as exc:
        service.audit.record(
            "login",
            input_payload={"username": payload.username},
            status=AuditStatus.ERROR.value,
            error=str(exc),
            duration_ms=timer.duration_ms,
            actor=payload.username,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    service.audit.record(
        "login",
        output_payload={"user_id": issued.user_id, "role": issued.role},
        status=AuditStatus.SUCCESS.value,
        duration_ms=timer.duration_ms,
        user_id=issued.user_id,
        actor=issued.username,
    )
    user = service.users.get(issued.user_id)
    return TokenOut(
        access_token=issued.token,
        expires_at=issued.expires_at,
        user=user_out(user),
    )


@router.post("/logout", summary="Выйти: токен отзывается сразу")
def logout(
    request: Request,
    principal: Principal = Depends(get_principal),
    service: AuthService = Depends(get_auth_service),
) -> dict:
    token = _bearer(request)
    revoked = bool(token and service.logout(token))
    service.audit.record(
        "logout",
        output_payload={"revoked": revoked},
        status=AuditStatus.SUCCESS.value,
        user_id=principal.user_id,
        actor=principal.username,
    )
    return {"ok": True, "revoked": revoked}


@router.get("/me", response_model=MeOut, summary="Кто я и что мне можно")
def me(
    principal: Principal = Depends(get_principal),
    service: AuthService = Depends(get_auth_service),
) -> MeOut:
    user = service.users.get(principal.id) if principal.kind == "user" else None
    return MeOut(
        kind=principal.kind,
        username=principal.username,
        role=principal.role,
        user=user_out(user) if user else None,
    )
