"""Алерты: то, о чём владелец должен узнать раньше заказчика (этап 6).

Правило: **алерт — про то, что сломается само**, а не про «всё хорошо». Четыре причины, каждая
из которых уже стоила бы денег:

* `provider_failing` — после последней ошибки модели не было ни одного успешного разбора:
  система формально работает, а решения не выносит;
* `idle` — заявки ждут разбора, а успешных разборов нет дольше получаса: обычно это упавший
  воркер или кончившийся ключ;
* `disk` — свободного места меньше 10 %: SQLite в этом состоянии начинает отказывать на записи,
  и это уже потеря заявок;
* `migration` — миграции не применены: код новее схемы, и поля, которые он читает, отсутствуют.

Все проверки — чистые функции от чисел: в тестах не нужны ни диск, ни модель, ни почта.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

CRITICAL = "critical"
WARNING = "warning"

IDLE_MINUTES = 30
DISK_LOW_PERCENT = 10.0


@dataclass(slots=True)
class Alert:
    code: str
    severity: str
    title: str
    detail: str

    @property
    def is_critical(self) -> bool:
        return self.severity == CRITICAL

    def line(self) -> str:
        mark = "КРИТИЧНО" if self.is_critical else "внимание"
        return f"[{mark}] {self.title}: {self.detail}"


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def provider_failing(
    *, last_ok_at: datetime | None, last_error_at: datetime | None, last_error: str | None = None
) -> Alert | None:
    """Ошибка после последнего успеха: модель недоступна или ключ не тот."""
    last_ok_at, last_error_at = _aware(last_ok_at), _aware(last_error_at)
    if last_error_at is None:
        return None
    if last_ok_at is not None and last_ok_at >= last_error_at:
        return None
    since = f"{last_error_at:%d.%m %H:%M}"
    return Alert(
        code="provider_failing",
        severity=CRITICAL,
        title="Модель в ошибке",
        detail=f"с {since} нет успешных разборов; последняя ошибка: {(last_error or 'без текста')[:200]}",
    )


def idle(
    *,
    pending: int,
    last_ok_at: datetime | None,
    now: datetime | None = None,
    idle_minutes: int = IDLE_MINUTES,
) -> Alert | None:
    """Заявки ждут, а разборов нет дольше получаса."""
    if pending <= 0:
        return None
    now = _aware(now) or datetime.now(UTC)
    last_ok_at = _aware(last_ok_at)
    if last_ok_at is not None and now - last_ok_at < timedelta(minutes=idle_minutes):
        return None
    if last_ok_at is None:
        detail = f"{pending} заявок ждут разбора, успешных разборов ещё не было"
    else:
        hours = (now - last_ok_at).total_seconds() / 3600
        detail = f"{pending} заявок ждут разбора, последний успешный — {hours:.1f} ч назад"
    return Alert(code="idle", severity=WARNING, title="Разбор простаивает", detail=detail)


def disk_low(free_percent: float | None, path: str = "", threshold: float = DISK_LOW_PERCENT) -> Alert | None:
    """Свободное место меньше порога: SQLite начнёт отказывать на записи."""
    if free_percent is None or free_percent >= threshold:
        return None
    where = f" ({path})" if path else ""
    return Alert(
        code="disk",
        severity=CRITICAL,
        title="Мало места на диске",
        detail=f"свободно {free_percent:.1f} %{where}, порог {threshold:.0f} %",
    )


def migration_pending(pending: list[str] | None) -> Alert | None:
    """Код новее схемы: миграции не применены."""
    if not pending:
        return None
    return Alert(
        code="migration",
        severity=CRITICAL,
        title="Миграции не применены",
        detail="ждут применения: " + ", ".join(str(item) for item in pending),
    )


def collect(
    *,
    last_ok_at: datetime | None = None,
    last_error_at: datetime | None = None,
    last_error: str | None = None,
    pending: int = 0,
    disk_free_percent: float | None = None,
    disk_path: str = "",
    migration_pending_versions: list[str] | None = None,
    now: datetime | None = None,
    idle_minutes: int = IDLE_MINUTES,
) -> list[Alert]:
    """Все сработавшие алерты. Критичные — первыми: их читают в первую очередь."""
    found = [
        provider_failing(last_ok_at=last_ok_at, last_error_at=last_error_at, last_error=last_error),
        disk_low(disk_free_percent, disk_path),
        migration_pending(migration_pending_versions),
        idle(pending=pending, last_ok_at=last_ok_at, now=now, idle_minutes=idle_minutes),
    ]
    alerts = [item for item in found if item is not None]
    return sorted(alerts, key=lambda item: 0 if item.is_critical else 1)


def render(alerts: list[Alert]) -> str:
    if not alerts:
        return "Алертов нет: модель отвечает, место есть, схема совпадает."
    return "\n".join(item.line() for item in alerts)
