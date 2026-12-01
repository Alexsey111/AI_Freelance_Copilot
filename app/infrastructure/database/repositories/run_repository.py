"""Репозиторий прогонов (миграция 0001, урок 2: схема из вопросов).

Здесь же лежат три вопроса к базе из урока 2, на которые отвечает эта таблица:
доля решений, ушедших человеку, по прогонам; что изменилось между прогонами;
и стоимость прогона (стоимость приходит из `scripts/measure_cost.py`, в базе она
пока не хранится --- это открытый пункт, см. gaps.md).
"""

from __future__ import annotations

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.domain.models.run import Run
from app.infrastructure.database.models import AnalysisModel, AuditRunModel, RunModel, utcnow

STATUS_REVIEW = "review"


def _to_domain(model: RunModel) -> Run:
    return Run(
        id=model.id,
        kind=model.kind,
        status=model.status,
        model=model.model,
        prompt_version=model.prompt_version,
        profile_id=model.profile_id,
        orders_total=model.orders_total,
        orders_review=model.orders_review,
        note=model.note,
        started_at=model.started_at,
        finished_at=model.finished_at,
        tokens_in=model.tokens_in,
        tokens_out=model.tokens_out,
        latency_ms=model.latency_ms,
        cost_rub=model.cost_rub,
    )


class RunRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, run: Run) -> Run:
        model = RunModel(
            kind=run.kind,
            status=run.status,
            model=run.model,
            prompt_version=run.prompt_version,
            profile_id=run.profile_id,
            orders_total=run.orders_total,
            orders_review=run.orders_review,
            note=run.note,
        )
        self.session.add(model)
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)

    def get(self, run_id: int) -> Run | None:
        model = self.session.get(RunModel, run_id)
        return _to_domain(model) if model else None

    def list(self, limit: int = 20) -> list[Run]:
        stmt = select(RunModel).order_by(RunModel.id.desc()).limit(limit)
        return [_to_domain(model) for model in self.session.execute(stmt).scalars().all()]

    def count_decisions(self, run_id: int) -> tuple[int, int]:
        """(всего решений, решений с needs_review) по прогону --- одним запросом."""
        stmt = select(
            func.count(AnalysisModel.id),
            func.coalesce(func.sum(case((AnalysisModel.needs_review.is_(True), 1), else_=0)), 0),
        ).where(AnalysisModel.run_id == run_id)
        total, review = self.session.execute(stmt).one()
        return int(total or 0), int(review or 0)

    def count_audit(self, run_id: int) -> int:
        stmt = select(func.count()).select_from(AuditRunModel).where(AuditRunModel.run_id == run_id)
        return int(self.session.execute(stmt).scalar_one())

    def add_usage(
        self,
        run_id: int,
        *,
        tokens_in: int | None,
        tokens_out: int | None,
        latency_ms: int | None,
        cost_rub: float | None,
    ) -> None:
        """Накапливает расход: прогон — это сумма вызовов, а не последний вызов.

        NULL остаётся NULL, если провайдер ничего не вернул: прогон без usage не должен
        выглядеть как прогон за ноль токенов.
        """
        model = self.session.get(RunModel, run_id)
        if model is None:
            return
        if tokens_in is not None:
            model.tokens_in = (model.tokens_in or 0) + tokens_in
        if tokens_out is not None:
            model.tokens_out = (model.tokens_out or 0) + tokens_out
        if latency_ms is not None:
            model.latency_ms = (model.latency_ms or 0) + latency_ms
        if cost_rub is not None:
            model.cost_rub = round((model.cost_rub or 0.0) + cost_rub, 6)
        self.session.flush()

    def close(self, run_id: int, status: str) -> Run | None:
        """Закрывает прогон и фиксирует итог по фактическим записям, а не по словам."""
        model = self.session.get(RunModel, run_id)
        if model is None:
            return None
        total, review = self.count_decisions(run_id)
        model.orders_total = total
        model.orders_review = review
        # Расход прогона — сумма по его же анализам, а не счётчик, который кто-то вёл
        # по дороге. Прогон, закрытый дважды, получит одно и то же число.
        usage = self.session.execute(
            select(
                func.sum(AnalysisModel.tokens_in),
                func.sum(AnalysisModel.tokens_out),
                func.sum(AnalysisModel.cost_rub),
                func.count(AnalysisModel.cost_rub),
            ).where(AnalysisModel.run_id == run_id)
        ).one()
        tokens_in, tokens_out, cost, priced = usage
        if tokens_in is not None:
            model.tokens_in = int(tokens_in)
        if tokens_out is not None:
            model.tokens_out = int(tokens_out)
        if priced:
            model.cost_rub = round(float(cost or 0.0), 6)
        model.status = status
        model.finished_at = utcnow()
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)
