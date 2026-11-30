"""Сессии входа и ключи машина-машина (миграция 0013).

Наружу отсюда уходят только доменные объекты без хешей: репозиторий — единственное
место, где вообще видно `token_hash`/`key_hash`, и то лишь для поиска.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models.user import User
from app.infrastructure.database.models import (
    ApiKeyModel,
    AuthSessionModel,
    UserModel,
    utcnow,
)


@dataclass(slots=True)
class SessionRecord:
    id: int
    user_id: int
    expires_at: datetime
    revoked_at: datetime | None


@dataclass(slots=True)
class ApiKeyRecord:
    id: int
    name: str
    role: str
    is_active: bool
    created_at: datetime | None
    last_used_at: datetime | None


class AuthRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    # --- сессии людей ---
    def create_session(self, user_id: int, token_hash: str, expires_at: datetime) -> int:
        model = AuthSessionModel(user_id=user_id, token_hash=token_hash, expires_at=expires_at)
        self.session.add(model)
        self.session.flush()
        return model.id

    def find_session(self, token_hash: str) -> tuple[User, SessionRecord] | None:
        stmt = (
            select(AuthSessionModel, UserModel)
            .join(UserModel, UserModel.id == AuthSessionModel.user_id)
            .where(AuthSessionModel.token_hash == token_hash)
        )
        row = self.session.execute(stmt).first()
        if row is None:
            return None
        session_model, user_model = row
        user = User(
            id=user_model.id,
            username=user_model.username,
            display_name=user_model.display_name or "",
            role=user_model.role,
            is_active=bool(user_model.is_active),
            password_hash=user_model.password_hash,
            created_at=user_model.created_at,
            updated_at=user_model.updated_at,
        )
        return user, SessionRecord(
            id=session_model.id,
            user_id=session_model.user_id,
            expires_at=session_model.expires_at,
            revoked_at=session_model.revoked_at,
        )

    def revoke_session(self, token_hash: str) -> bool:
        stmt = select(AuthSessionModel).where(AuthSessionModel.token_hash == token_hash)
        model = self.session.execute(stmt).scalars().first()
        if model is None or model.revoked_at is not None:
            return False
        model.revoked_at = utcnow()
        self.session.flush()
        return True

    def revoke_user_sessions(self, user_id: int) -> int:
        stmt = select(AuthSessionModel).where(
            AuthSessionModel.user_id == user_id, AuthSessionModel.revoked_at.is_(None)
        )
        count = 0
        for model in self.session.execute(stmt).scalars().all():
            model.revoked_at = utcnow()
            count += 1
        self.session.flush()
        return count

    # --- ключи машин ---
    def create_api_key(self, name: str, key_hash: str, role: str) -> ApiKeyRecord:
        model = ApiKeyModel(name=name.strip().lower(), key_hash=key_hash, role=role)
        self.session.add(model)
        self.session.flush()
        self.session.refresh(model)
        return _api_key_to_domain(model)

    def find_api_key(self, key_hash: str) -> ApiKeyRecord | None:
        stmt = select(ApiKeyModel).where(ApiKeyModel.key_hash == key_hash)
        model = self.session.execute(stmt).scalars().first()
        return _api_key_to_domain(model) if model else None

    def list_api_keys(self) -> list[ApiKeyRecord]:
        stmt = select(ApiKeyModel).order_by(ApiKeyModel.id)
        return [_api_key_to_domain(model) for model in self.session.execute(stmt).scalars().all()]

    def get_api_key(self, key_id: int) -> ApiKeyRecord | None:
        model = self.session.get(ApiKeyModel, key_id)
        return _api_key_to_domain(model) if model else None

    def deactivate_api_key(self, key_id: int) -> ApiKeyRecord | None:
        model = self.session.get(ApiKeyModel, key_id)
        if model is None:
            return None
        model.is_active = False
        self.session.flush()
        return _api_key_to_domain(model)

    def touch_api_key(self, key_id: int) -> None:
        model = self.session.get(ApiKeyModel, key_id)
        if model is not None:
            model.last_used_at = utcnow()
            self.session.flush()


def _api_key_to_domain(model: ApiKeyModel) -> ApiKeyRecord:
    return ApiKeyRecord(
        id=model.id,
        name=model.name,
        role=model.role,
        is_active=bool(model.is_active),
        created_at=model.created_at,
        last_used_at=model.last_used_at,
    )
