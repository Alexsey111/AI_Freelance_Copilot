"""Пароли и токены (правило домена, не деталь установки): Argon2id для паролей, SHA-256 для токенов.

Почему так: пароль человека — низкоэнтропийный, его надо считать медленно (Argon2id).
Токен сессии — 32 случайных байта, его перебор бессмысленен, и считать его медленно
нельзя: это делается на каждом запросе. Поэтому токен хранится как SHA-256.
"""

from __future__ import annotations

import hashlib
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher()  # Argon2id с параметрами по умолчанию (RFC 9106)

# Пароли короче этого не принимаем даже от администратора.
MIN_PASSWORD_LENGTH = 8


class PasswordTooShort(ValueError):
    """Пароль не соответствует минимальной длине."""


def hash_password(password: str) -> str:
    _check_password(password)
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """Параметры Argon2 поменялись — при следующем входе хеш пересчитать."""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def new_token() -> str:
    """Токен сессии/ключ машины. Показывается один раз и нигде не хранится открытым."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_password() -> str:
    """Временный пароль для нового пользователя — 4 группы по 4 символа."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    groups = ["".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4)]
    return "-".join(groups)


def _check_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise PasswordTooShort(
            f"Пароль короче {MIN_PASSWORD_LENGTH} символов — так нельзя"
        )
