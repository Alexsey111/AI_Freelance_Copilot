"""Отклики на заявки: журнал, деньги за отклики, воронка (ТЗ §25).

Зачем репозиторий, если можно было оставить запросы в роутере: роутер не должен знать
ORM-модели. Иначе переименование колонки тянет правку HTTP-слоя, а тест «API не импортирует
модели» (`tests/contract/test_layers.py`) краснеет — и правильно делает.

Логика, которая здесь живёт, — не «удобная обёртка», а правила:
* повторный отклик на ту же заявку в тот же день — это исправление первого факта, а не
  второй платный отклик (на биржах попытка стоит денег: двойной клик не должен стоить дважды);
* статус `hired` переводит заявку в «принято» здесь же, чтобы не забыть это в роутере.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infrastructure.database.models import OrderModel, ResponseModel


class ResponseRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    # --- чтение ---
    def recent(self, limit: int = 100) -> list[ResponseModel]:
        return list(
            self.session.execute(
                select(ResponseModel).order_by(ResponseModel.id.desc()).limit(limit)
            )
            .scalars()
            .all()
        )

    def titles_for(self, order_ids: list[int]) -> dict[int, str]:
        """Названия заявок одним запросом: список откликов не должен давать N+1."""
        ids = [order_id for order_id in order_ids if order_id is not None]
        if not ids:
            return {}
        rows = self.session.execute(select(OrderModel).where(OrderModel.id.in_(ids))).scalars()
        return {row.id: row.title for row in rows}

    def get(self, response_id: int) -> ResponseModel | None:
        return self.session.get(ResponseModel, response_id)

    def order(self, order_id: int) -> OrderModel | None:
        return self.session.get(OrderModel, order_id)

    def find_same_day(self, order_id: int, platform: str, day: date) -> ResponseModel | None:
        return (
            self.session.execute(
                select(ResponseModel).where(
                    ResponseModel.order_id == order_id,
                    ResponseModel.platform == platform,
                    func.date(ResponseModel.sent_at) == day.isoformat(),
                )
            )
            .scalars()
            .first()
        )

    def all_rows(self) -> list[ResponseModel]:
        return list(self.session.execute(select(ResponseModel)).scalars().all())

    def order_money(self) -> dict[int, float]:
        """Бюджет каждой заявки: (id → деньги). Один запрос, а не запрос на отклик."""
        rows = self.session.execute(select(OrderModel)).scalars()
        return {
            order.id: float(order.budget_min or order.budget_max or 0.0)
            for order in rows
        }

    # --- запись ---
    def create(
        self,
        *,
        order_id: int,
        platform: str,
        cost_rub: float | None,
        status: str,
        note: str | None,
        sent_at: datetime | None = None,
    ) -> ResponseModel:
        row = ResponseModel(
            order_id=order_id,
            platform=platform,
            sent_at=sent_at or datetime.now(UTC),
            cost_rub=cost_rub,
            status=status,
            note=note,
        )
        self.session.add(row)
        return row

    def apply_status(self, row: ResponseModel, status: str) -> None:
        """Смена статуса отклика с одним правилом: «наняли» — значит заявка принята."""
        row.status = status
        if status == "hired":
            order = self.session.get(OrderModel, row.order_id)
            if order is not None:
                order.status = "approved"

    def commit(self) -> None:
        self.session.commit()

    def refresh(self, row: ResponseModel) -> None:
        self.session.refresh(row)
