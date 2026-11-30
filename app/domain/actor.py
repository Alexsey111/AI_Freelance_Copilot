"""Кто выполняет запрос: пользователь за экраном или ключ машины.

Живёт в `ContextVar`, как прогон: аудит и бизнес-логика берут автора сами, а не получают
его аргументом в двадцати местах. Контекст выставляется на границе запроса (middleware),
в глубине его никто не меняет.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

# viewer читает, manager делает, admin управляет доступом и правилами.
ROLE_LEVELS = {"viewer": 1, "manager": 2, "admin": 3}
ROLE_LABELS = {"viewer": "наблюдатель", "manager": "менеджер", "admin": "администратор"}


def role_at_least(role: str, minimum: str) -> bool:
    return ROLE_LEVELS.get(role, 0) >= ROLE_LEVELS.get(minimum, 99)


@dataclass(frozen=True, slots=True)
class Principal:
    """Автор запроса. `kind` — user (сессия) или api_key (агент, n8n, окно)."""

    kind: str
    id: int
    username: str
    role: str

    @property
    def is_machine(self) -> bool:
        return self.kind == "api_key"

    @property
    def user_id(self) -> int | None:
        """Для аудита: у ключа машины пользователя нет, только имя ключа."""
        return self.id if self.kind == "user" else None


_current: ContextVar[Principal | None] = ContextVar("current_principal", default=None)


def current_principal() -> Principal | None:
    return _current.get()


@contextmanager
def actor_scope(principal: Principal | None) -> Iterator[Principal | None]:
    token = _current.set(principal)
    try:
        yield principal
    finally:
        _current.reset(token)
