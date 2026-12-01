"""Сводка за период: числа для отчёта руководителю и экрана статистики.

Правило, ради которого модуль отдельный: **числа считает SQL, а не Python по выборке**.
Отчёт, который «примерно совпадает» с базой, — худший вид отчёта: на первом же вопросе
«почему тут 14, а в журнале 15» он перестаёт быть аргументом.

Что считается:
* `received` — заявки, созданные в периоде;
* `processed` — из них разобранные (есть анализ);
* `awaiting_human` — у последнего анализа `needs_review`;
* `failed` — анализы с ошибкой в периоде;
* `lost` — созданные в периоде, без анализа и старше SLA: это и есть «потеряно»;
* `avg_response_hours` — от создания заявки до первого анализа;
* `cost_rub` — расход по анализам периода (`None`, если ни у одного нет цены);
* `by_channel` — по источнику заявки.

Период — полуинтервал `[since, until)`: два соседних отчёта не считают одну заявку дважды.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infrastructure.database.models import AnalysisModel, OrderModel


@dataclass(slots=True)
class PeriodStats:
    period_from: datetime
    period_to: datetime
    received: int = 0
    processed: int = 0
    awaiting_human: int = 0
    failed: int = 0
    lost: int = 0
    avg_response_hours: float | None = None
    cost_rub: float | None = None
    priced_analyses: int = 0
    by_channel: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "period_from": self.period_from.isoformat(),
            "period_to": self.period_to.isoformat(),
            "received": self.received,
            "processed": self.processed,
            "awaiting_human": self.awaiting_human,
            "failed": self.failed,
            "lost": self.lost,
            "avg_response_hours": self.avg_response_hours,
            "cost_rub": self.cost_rub,
            "priced_analyses": self.priced_analyses,
            "by_channel": self.by_channel,
        }


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class ReportRepository:
    """Агрегаты по периоду. Один класс — чтобы отчёт, экран и письмо считали одинаково."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def summary(
        self, since: datetime, until: datetime, *, sla_hours: int = 4, now: datetime | None = None
    ) -> PeriodStats:
        since, until = _aware(since), _aware(until)
        now = _aware(now or datetime.now(UTC))
        stats = PeriodStats(period_from=since, period_to=until)

        window = (OrderModel.created_at >= since, OrderModel.created_at < until)
        stats.received = int(
            self.session.execute(select(func.count(OrderModel.id)).where(*window)).scalar() or 0
        )

        # Разобрано: у заявки периода есть хотя бы один анализ.
        analysed_ids = select(AnalysisModel.order_id).where(
            AnalysisModel.order_id.is_not(None)
        )
        stats.processed = int(
            self.session.execute(
                select(func.count(OrderModel.id)).where(*window, OrderModel.id.in_(analysed_ids))
            ).scalar()
            or 0
        )

        stats.awaiting_human = int(
            self.session.execute(
                select(func.count(OrderModel.id)).where(
                    *window, OrderModel.needs_review.is_(True)
                )
            ).scalar()
            or 0
        )

        stats.failed = int(
            self.session.execute(
                select(func.count(AnalysisModel.id)).where(
                    AnalysisModel.created_at >= since,
                    AnalysisModel.created_at < until,
                    AnalysisModel.error.is_not(None),
                )
            ).scalar()
            or 0
        )

        priced, cost = self.session.execute(
            select(
                func.count(AnalysisModel.cost_rub),
                func.sum(AnalysisModel.cost_rub),
            ).where(
                AnalysisModel.created_at >= since,
                AnalysisModel.created_at < until,
                AnalysisModel.cost_rub.is_not(None),
            )
        ).one()
        stats.priced_analyses = int(priced or 0)
        stats.cost_rub = float(cost) if cost is not None else None

        # Потеряно: создано в периоде, анализа нет, и с момента создания прошло больше SLA.
        stale_before = now - timedelta(hours=max(1, int(sla_hours)))
        stats.lost = int(
            self.session.execute(
                select(func.count(OrderModel.id)).where(
                    *window,
                    OrderModel.created_at < stale_before,
                    OrderModel.id.not_in(analysed_ids),
                )
            ).scalar()
            or 0
        )

        channels = self.session.execute(
            select(OrderModel.source, func.count(OrderModel.id))
            .where(*window)
            .group_by(OrderModel.source)
        ).all()
        stats.by_channel = {str(source or "unknown"): int(count) for source, count in channels}

        first_analysis = (
            select(
                AnalysisModel.order_id.label("order_id"),
                func.min(AnalysisModel.created_at).label("first_at"),
            )
            .group_by(AnalysisModel.order_id)
            .subquery()
        )
        pairs = self.session.execute(
            select(OrderModel.created_at, first_analysis.c.first_at)
            .join(first_analysis, first_analysis.c.order_id == OrderModel.id)
            .where(*window)
        ).all()
        gaps = [
            (_aware(first) - _aware(created)).total_seconds() / 3600
            for created, first in pairs
            if created and first
        ]
        stats.avg_response_hours = round(sum(gaps) / len(gaps), 2) if gaps else None
        return stats


JOURNAL_LIMIT = 50_000
COLUMNS = [
    "id", "created_at", "source", "title", "client", "status", "budget_min",
    "recommendation", "needs_review", "match_score", "error", "cost_rub",
]


def journal_rows(session: Session, since: datetime, until: datetime) -> list[dict]:
    """Журнал за период: заявка + последний анализ. Строки — словари под CSV/XLSX.

    Здесь, а не в API: слой API не трогает ORM-модели (гейт слоёв), и это правильно —
    выгрузка и экран обязаны считать одинаково.
    """
    since, until = _aware(since), _aware(until)
    orders = session.execute(
        select(OrderModel)
        .where(OrderModel.created_at >= since, OrderModel.created_at < until)
        .order_by(OrderModel.created_at)
        .limit(JOURNAL_LIMIT)
    ).scalars().all()
    if not orders:
        return []
    analyses = session.execute(
        select(AnalysisModel).where(AnalysisModel.order_id.in_([order.id for order in orders]))
    ).scalars().all()
    by_order: dict[int, AnalysisModel] = {}
    for analysis in sorted(
        analyses, key=lambda item: item.created_at or datetime.min.replace(tzinfo=UTC)
    ):
        if analysis.order_id is not None:
            by_order[analysis.order_id] = analysis
    rows = []
    for order in orders:
        analysis = by_order.get(order.id)
        rows.append(
            {
                "id": order.id,
                "created_at": order.created_at.isoformat() if order.created_at else "",
                "source": order.source or "",
                "title": order.title or "",
                "client": order.client_name or "",
                "status": order.status or "",
                "budget_min": "" if order.budget_min is None else order.budget_min,
                "recommendation": (analysis.recommendation if analysis else "") or "",
                "needs_review": "" if analysis is None else ("да" if analysis.needs_review else "нет"),
                "match_score": "" if analysis is None or analysis.match_score is None else analysis.match_score,
                "error": (analysis.error if analysis else "") or "",
                "cost_rub": "" if analysis is None or analysis.cost_rub is None else analysis.cost_rub,
            }
        )
    return rows


def render_text(stats: PeriodStats) -> str:
    """Отчёт для письма: сначала числа, потом каналы. Без таблиц и вложений."""
    cost = "нет данных о цене" if stats.cost_rub is None else f"{stats.cost_rub:,.2f} ₽"
    response = "нет данных" if stats.avg_response_hours is None else f"{stats.avg_response_hours:.1f} ч"
    channels = ", ".join(f"{name}: {count}" for name, count in sorted(stats.by_channel.items()))
    return "\n".join(
        [
            f"Отчёт за период {stats.period_from:%d.%m.%Y %H:%M} — {stats.period_to:%d.%m.%Y %H:%M}",
            "",
            f"Пришло:                {stats.received}",
            f"Обработано:            {stats.processed}",
            f"Ждёт человека:         {stats.awaiting_human}",
            f"Потеряно (нет разбора): {stats.lost}",
            f"Ошибок разбора:        {stats.failed}",
            f"Средний ответ:         {response}",
            f"Расход на разбор:      {cost}",
            "",
            f"Каналы: {channels or 'нет данных'}",
        ]
    )


def render_html(stats: PeriodStats) -> str:
    """HTML-письмо: те же числа, читаемые в почте, без внешних картинок."""
    cost = "нет данных о цене" if stats.cost_rub is None else f"{stats.cost_rub:,.2f} ₽"
    response = "нет данных" if stats.avg_response_hours is None else f"{stats.avg_response_hours:.1f} ч"
    rows = [
        ("Пришло", stats.received),
        ("Обработано", stats.processed),
        ("Ждёт человека", stats.awaiting_human),
        ("Потеряно (нет разбора)", stats.lost),
        ("Ошибок разбора", stats.failed),
        ("Средний ответ", response),
        ("Расход на разбор", cost),
    ]
    body = "".join(
        f"<tr><td style='padding:4px 12px 4px 0;color:#555'>{name}</td>"
        f"<td style='padding:4px 0;font-weight:600'>{value}</td></tr>"
        for name, value in rows
    )
    channels = ", ".join(f"{name}: {count}" for name, count in sorted(stats.by_channel.items()))
    return (
        "<div style=\"font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:14px\">"
        f"<h3 style='margin:0 0 8px'>Входящие заявки за период</h3>"
        f"<p style='color:#666;margin:0 0 12px'>{stats.period_from:%d.%m.%Y} — {stats.period_to:%d.%m.%Y}</p>"
        f"<table style='border-collapse:collapse'>{body}</table>"
        f"<p style='color:#666;margin-top:12px'>Каналы: {channels or 'нет данных'}</p>"
        "</div>"
    )
