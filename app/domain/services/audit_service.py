"""Журнал аудита (ТЗ §8, §29.4): любой запуск пишется, даже если он упал."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.domain.actor import current_principal
from app.domain.models.audit import AuditRun, AuditStatus

# Поля, которые маскируются по имени (ключи не логируем никогда).
SENSITIVE_KEYS = {
    "api_key",
    "openai_api_key",
    "llm_api_key",
    "authorization",
    "password",
    "token",
}

# Имена, которые надо ловить не по точному совпадению, а по смыслу: access_token,
# refresh-token, api-key, client_secret, X-Api-Key. Сравниваем «уплотнённое» имя.
SENSITIVE_KEY_SUFFIXES = ("token", "secret", "password", "apikey", "passwd")
SENSITIVE_KEY_NAMES = {"authorization", "auth", "credentials", "cookie", "setcookie"}

# Значения, которые маскируются в любом тексте: ключи провайдеров и заголовки авторизации.
# Маска по имени не спасает: `access_token`, `api-key` и текст ошибки провайдера с фрагментом
# ключа уходят в аудит как есть, а аудит отдаётся в интерфейс.
VALUE_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|token|secret)\b\s*[:=]\s*\S{8,}"),
)
MASK = "***"


def _is_sensitive_key(key: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", key.lower())
    return (
        key.lower() in SENSITIVE_KEYS
        or compact in SENSITIVE_KEY_NAMES
        or compact.endswith(SENSITIVE_KEY_SUFFIXES)
    )


def mask_secrets(text: str) -> str:
    """Маскирует секреты в свободном тексте (сообщения ошибок, сырой ответ провайдера)."""
    masked = text
    for pattern in VALUE_PATTERNS:
        masked = pattern.sub(MASK, masked)
    return masked


def _sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (MASK if _is_sensitive_key(str(key)) else _sanitize(val))
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        value = mask_secrets(value)
        if len(value) > 4000:
            return value[:4000] + "...[обрезано]"
        return value
    return value


def to_json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(_sanitize(value), ensure_ascii=False, default=str)


@dataclass(slots=True)
class AuditTimer:
    """Замер длительности операции (ТЗ §34: среднее время AI-анализа)."""

    started_at: datetime

    @classmethod
    def start(cls) -> AuditTimer:
        return cls(started_at=datetime.now(UTC))

    @property
    def duration_ms(self) -> int:
        delta = datetime.now(UTC) - self.started_at
        return int(delta.total_seconds() * 1000)


class AuditService:
    """Запись в журнал аудита. Единственный путь попадания данных в таблицу audit_runs."""

    def __init__(self, audit_repository) -> None:
        self.audit = audit_repository

    def record(
        self,
        action: str,
        *,
        input_payload: Any = None,
        output_payload: Any = None,
        status: str = AuditStatus.SUCCESS.value,
        error: str | None = None,
        duration_ms: int | None = None,
        order_id: int | None = None,
        user_id: int | None = None,
        actor: str | None = None,
    ) -> AuditRun:
        # Автор: явный аргумент (вход/выход, CLI) или тот, кто пришёл с запросом.
        principal = current_principal()
        if user_id is None and principal is not None:
            user_id = principal.user_id
        if actor is None and principal is not None:
            actor = principal.username
        return self.audit.add(
            AuditRun(
                action=action,
                order_id=order_id,
                input=to_json(input_payload),
                output=to_json(output_payload),
                status=status,
                error=mask_secrets(error) if error else error,
                duration_ms=duration_ms,
                user_id=user_id,
                actor=actor,
            )
        )
