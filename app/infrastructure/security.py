"""Совместимый фасад: правила паролей и токенов живут в домене.

Домен не имеет права импортировать infrastructure, а политика пароля — это правило домена
(минимальная длина, Argon2id, SHA-256 для токенов), а не деталь установки. Модуль оставлен,
чтобы старые импорты не ломались; новые берут `app.domain.security`.
"""

from app.domain.security import (  # noqa: F401
    MIN_PASSWORD_LENGTH,
    PasswordTooShort,
    generate_password,
    hash_password,
    hash_token,
    needs_rehash,
    new_token,
    verify_password,
)
