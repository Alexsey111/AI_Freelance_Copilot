"""Запись о ключе машины: то, что видит человек, без самого ключа.

Ключ показывается один раз при выдаче; в базе только SHA-256. Доменный тип, потому что
сервис доступа возвращает его наружу и не должен зависеть от слоя хранения.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(slots=True)
class ApiKeyRecord:
    id: int
    name: str
    role: str
    is_active: bool
    created_at: datetime | None
    last_used_at: datetime | None
