"""Пользователи и доступ по паролю (миграция 0013)."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.domain.models.user import User
from app.infrastructure.database.models import UserModel, utcnow


def _to_domain(model: UserModel) -> User:
    return User(
        id=model.id,
        username=model.username,
        display_name=model.display_name or "",
        role=model.role,
        is_active=bool(model.is_active),
        password_hash=model.password_hash,
        last_login_at=model.last_login_at,
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


class UserRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def count(self) -> int:
        return int(self.session.execute(select(func.count(UserModel.id))).scalar_one())

    def list(self) -> list[User]:
        stmt = select(UserModel).order_by(UserModel.username)
        return [_to_domain(model) for model in self.session.execute(stmt).scalars().all()]

    def get(self, user_id: int) -> User | None:
        model = self.session.get(UserModel, user_id)
        return _to_domain(model) if model else None

    def get_by_username(self, username: str) -> User | None:
        stmt = select(UserModel).where(UserModel.username == username.strip().lower())
        model = self.session.execute(stmt).scalars().first()
        return _to_domain(model) if model else None

    def add(
        self,
        *,
        username: str,
        password_hash: str,
        role: str,
        display_name: str = "",
    ) -> User:
        model = UserModel(
            username=username.strip().lower(),
            display_name=display_name.strip(),
            password_hash=password_hash,
            role=role,
            is_active=True,
        )
        self.session.add(model)
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)

    def update(
        self,
        user_id: int,
        *,
        role: str | None = None,
        is_active: bool | None = None,
        display_name: str | None = None,
        password_hash: str | None = None,
    ) -> User | None:
        model = self.session.get(UserModel, user_id)
        if model is None:
            return None
        if role is not None:
            model.role = role
        if is_active is not None:
            model.is_active = is_active
        if display_name is not None:
            model.display_name = display_name.strip()
        if password_hash is not None:
            model.password_hash = password_hash
        model.updated_at = utcnow()
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)

    def touch_login(self, user_id: int) -> None:
        model = self.session.get(UserModel, user_id)
        if model is not None:
            model.last_login_at = utcnow()
            self.session.flush()
