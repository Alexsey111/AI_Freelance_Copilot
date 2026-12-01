"""Датчики для алертов: то, что читается из базы, диска и файлов миграций.

Отдельно от `app/domain/alerts.py` по той же причине, что и раньше: правила — в домене,
чтение состояния — здесь. Правило без датчика проверяется тестом, датчик без правила —
на живой базе.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infrastructure.database.models import AnalysisModel, OrderModel


@dataclass(slots=True)
class AnalysisPulse:
    last_ok_at: datetime | None = None
    last_error_at: datetime | None = None
    last_error: str | None = None


def analysis_pulse(session: Session) -> AnalysisPulse:
    """Последний успешный и последний ошибочный разбор."""
    pulse = AnalysisPulse()
    last_ok = session.execute(
        select(func.max(AnalysisModel.created_at)).where(AnalysisModel.error.is_(None))
    ).scalar()
    pulse.last_ok_at = last_ok
    row = session.execute(
        select(AnalysisModel.created_at, AnalysisModel.error)
        .where(AnalysisModel.error.is_not(None))
        .order_by(AnalysisModel.created_at.desc())
        .limit(1)
    ).first()
    if row:
        pulse.last_error_at, pulse.last_error = row[0], row[1]
    return pulse


def pending_orders(
    session: Session, *, sla_hours: int = 4, now: datetime | None = None
) -> int:
    """Заявки, которые ждут разбора дольше SLA: их и считаем «ждут»."""
    now = now or datetime.now(UTC)
    threshold = now - timedelta(hours=max(1, int(sla_hours)))
    analysed = select(AnalysisModel.order_id).where(AnalysisModel.order_id.is_not(None))
    return int(
        session.execute(
            select(func.count(OrderModel.id)).where(
                OrderModel.created_at < threshold,
                OrderModel.id.not_in(analysed),
            )
        ).scalar()
        or 0
    )


def disk_free_percent(path: str | Path = ".") -> float | None:
    """Свободное место в процентах; `None`, если путь недоступен (это не повод молчать)."""
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    if not usage.total:
        return None
    return round(usage.free / usage.total * 100, 1)


def pending_migrations(database_url: str) -> list[str]:
    """Версии миграций, которых нет в базе. Ошибку чтения отдаём как «не проверить»."""
    from app.infrastructure.database.migrate import pending_versions, sqlite_file_of

    path = sqlite_file_of(database_url)
    if path is None:
        return []
    try:
        return pending_versions(path)
    except Exception:  # noqa: BLE001 - недоступная база не должна валить проверку алертов
        return []
