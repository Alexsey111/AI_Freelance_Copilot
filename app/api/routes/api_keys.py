"""Ключи машина-машина: агент, n8n, локальное окно. Только администратор."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.auth_deps import require_admin
from app.api.dependencies import get_auth_service
from app.api.schemas.auth import ApiKeyCreatedOut, ApiKeyIn, ApiKeyOut
from app.domain.actor import Principal
from app.domain.services.auth_service import AuthError, AuthService, UserConflict

router = APIRouter(
    prefix="/api-keys",
    tags=["api-keys"],
    dependencies=[Depends(require_admin)],
)


def key_out(record) -> ApiKeyOut:
    return ApiKeyOut(
        id=record.id,
        name=record.name,
        role=record.role,
        is_active=record.is_active,
        created_at=record.created_at,
        last_used_at=record.last_used_at,
    )


@router.get("", response_model=list[ApiKeyOut], summary="Список ключей (без самих ключей)")
def list_keys(service: AuthService = Depends(get_auth_service)) -> list[ApiKeyOut]:
    return [key_out(record) for record in service.sessions.list_api_keys()]


@router.post(
    "",
    response_model=ApiKeyCreatedOut,
    status_code=status.HTTP_201_CREATED,
    summary="Выдать ключ машине",
    description="Ключ показывается один раз, в базе остаётся только SHA-256.",
)
def create_key(
    payload: ApiKeyIn,
    service: AuthService = Depends(get_auth_service),
    principal: Principal = Depends(require_admin),
) -> ApiKeyCreatedOut:
    try:
        record, raw = service.create_api_key(payload.name, payload.role)
    except UserConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    service.audit.record(
        "api_key.create",
        output_payload={"key_id": record.id, "name": record.name, "role": record.role},
        user_id=principal.user_id,
        actor=principal.username,
    )
    return ApiKeyCreatedOut(key=key_out(record), api_key=raw)


@router.delete("/{key_id}", response_model=ApiKeyOut, summary="Отозвать ключ")
def revoke_key(
    key_id: int,
    service: AuthService = Depends(get_auth_service),
    principal: Principal = Depends(require_admin),
) -> ApiKeyOut:
    try:
        record = service.revoke_api_key(key_id)
    except AuthError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    service.audit.record(
        "api_key.revoke",
        output_payload={"key_id": key_id, "name": record.name},
        user_id=principal.user_id,
        actor=principal.username,
    )
    return key_out(record)
