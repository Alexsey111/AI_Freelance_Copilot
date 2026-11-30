"""Доменная модель пользователя (миграция 0013)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(slots=True)
class User:
    id: int | None = None
    username: str = ""
    display_name: str = ""
    role: str = "viewer"
    is_active: bool = True
    # Хеш Argon2id. Наружу не отдаётся: API возвращает UserOut без него.
    password_hash: str = ""
    last_login_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
