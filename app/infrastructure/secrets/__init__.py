"""Секреты приложения: Windows Credential Manager вместо открытого `.env`.

Порядок поиска ключа модели: `LLM_API_KEY` в окружении/.env → Credential Manager →
пусто (провайдер скажет, что ключа нет). Переменная окружения первая не случайно:
разработчик и CI должны уметь переопределить хранилище, не трогая учётную запись.
"""

from __future__ import annotations

from app.infrastructure.secrets.constants import (
    CREDENTIAL_TARGET,
    CREDENTIAL_USERNAME,
)

__all__ = [
    "CREDENTIAL_TARGET",
    "CREDENTIAL_USERNAME",
    "delete_secret",
    "is_supported",
    "read_secret",
    "write_secret",
    "resolve_llm_api_key",
    "llm_api_key_source",
]


def is_supported() -> bool:
    from app.infrastructure.secrets.wincred import is_supported as _is_supported

    return _is_supported()


def read_secret(target: str = CREDENTIAL_TARGET) -> str | None:
    from app.infrastructure.secrets.wincred import read_secret as _read

    return _read(target)


def write_secret(
    value: str,
    target: str = CREDENTIAL_TARGET,
    username: str = CREDENTIAL_USERNAME,
) -> None:
    from app.infrastructure.secrets.wincred import write_secret as _write

    _write(value, target=target, username=username)


def delete_secret(target: str = CREDENTIAL_TARGET) -> bool:
    from app.infrastructure.secrets.wincred import delete_secret as _delete

    return _delete(target)


def resolve_llm_api_key(settings) -> str | None:
    """Ключ модели: сначала из настроек (env/.env), затем из Credential Manager."""
    value = getattr(settings, "llm_api_key", None)
    if value and str(value).strip():
        return str(value).strip()
    try:
        stored = read_secret(CREDENTIAL_TARGET)
    except Exception:  # noqa: BLE001 - на не-Windows и при сбое API приложение должно подняться
        return None
    return stored.strip() if stored and stored.strip() else None


def llm_api_key_source(settings) -> str:
    """Откуда взят ключ — для диагностики (`health`, отчёт), без самого значения."""
    value = getattr(settings, "llm_api_key", None)
    if value and str(value).strip():
        return "env"
    try:
        if read_secret(CREDENTIAL_TARGET):
            return "credential_manager"
    except Exception:  # noqa: BLE001
        return "unavailable"
    return "none"
