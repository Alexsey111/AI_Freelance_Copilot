"""Схемы входа, пользователей и ключей машин (этап 1).

Правило: `password_hash` и токены наружу не отдаются. Пароль, выданный системой,
показывается один раз в ответе на создание/сброс — это единственный момент, когда его
можно передать человеку.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

ROLE_PATTERN = "^(admin|manager|viewer)$"


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str = ""
    role: str
    is_active: bool
    last_login_at: datetime | None = None
    created_at: datetime | None = None


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    user: UserOut


class MeOut(BaseModel):
    kind: str
    username: str
    role: str
    user: UserOut | None = None


class UserCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=64)
    role: str = Field(default="viewer", pattern=ROLE_PATTERN)
    display_name: str = Field(default="", max_length=255)
    # Не задан — система выдаст пароль и покажет его один раз.
    password: str | None = Field(default=None, min_length=8, max_length=256)


class UserCreatedOut(BaseModel):
    user: UserOut
    # Пароль в открытом виде только в этом ответе. В базе — Argon2id.
    generated_password: str | None = None


class UserUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str | None = Field(default=None, pattern=ROLE_PATTERN)
    is_active: bool | None = None
    display_name: str | None = Field(default=None, max_length=255)


class PasswordResetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str | None = Field(default=None, min_length=8, max_length=256)


class PasswordResetOut(BaseModel):
    user: UserOut
    generated_password: str | None = None
    revoked_sessions: int


class ApiKeyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    role: str = Field(default="manager", pattern=ROLE_PATTERN)


class ApiKeyOut(BaseModel):
    id: int
    name: str
    role: str
    is_active: bool
    created_at: datetime | None = None
    last_used_at: datetime | None = None


class ApiKeyCreatedOut(BaseModel):
    key: ApiKeyOut
    # Ключ в открытом виде только здесь; в базе — SHA-256.
    api_key: str
