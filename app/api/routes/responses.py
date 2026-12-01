"""Журнал откликов: запись факта, воронка и цена одного найма.

Здесь нет и не будет кнопки «разослать отклики по всем заказам»: на биржах автоматическая
отправка запрещена правилами, а плата за отклик делает массовую рассылку убыточной.
Задача этого модуля — считать, во что обходится каждая попытка, чтобы решение «откликаться
или нет» принималось по деньгам.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.dependencies import get_session
from app.domain.responses import LABELS, STATUSES, funnel
from app.infrastructure.database.repositories.response_repository import ResponseRepository

router = APIRouter(prefix="/responses", tags=["responses"])


class ResponseIn(BaseModel):
    order_id: int
    platform: str = Field(default="manual", max_length=32)
    cost_rub: float | None = Field(default=None, ge=0, description="Сколько стоил отклик")
    status: str = Field(default="sent", description="sent | replied | hired | declined | silent")
    note: str | None = Field(default=None, max_length=500)


class ResponseOut(BaseModel):
    id: int
    order_id: int
    order_title: str
    platform: str
    sent_at: datetime
    cost_rub: float | None = None
    status: str
    status_label: str
    note: str | None = None


class FunnelOut(BaseModel):
    sent: int
    replied: int
    hired: int
    declined: int
    silent: int
    cost: float
    hired_money: float
    reply_rate: float | None = None
    hire_rate: float | None = None
    cost_per_hire: float | None = None
    cost_per_sent: float | None = None


def _to_out(row, title: str) -> ResponseOut:
    return ResponseOut(
        id=row.id,
        order_id=row.order_id,
        order_title=title,
        platform=row.platform,
        sent_at=row.sent_at,
        cost_rub=row.cost_rub,
        status=row.status,
        status_label=LABELS.get(row.status, row.status),
        note=row.note,
    )


@router.get("", response_model=list[ResponseOut], summary="Журнал откликов")
def list_responses(session=Depends(get_session), limit: int = 100) -> list[ResponseOut]:
    repo = ResponseRepository(session)
    rows = repo.recent(limit)
    titles = repo.titles_for([row.order_id for row in rows])
    return [_to_out(row, titles.get(row.order_id, "(заказ удалён)")) for row in rows]


@router.post("", response_model=ResponseOut, summary="Записать отправленный отклик")
def add_response(payload: ResponseIn, session=Depends(get_session)) -> ResponseOut:
    if payload.status not in STATUSES:
        raise HTTPException(
            status_code=422, detail=f"Недопустимый статус: допустимо {', '.join(STATUSES)}"
        )
    repo = ResponseRepository(session)
    order = repo.order(payload.order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"Заказ #{payload.order_id} не найден")
    # Повторный отклик на ту же заявку в тот же день — исправление первого факта,
    # а не второй платный отклик (на биржах попытка стоит денег).
    existing = repo.find_same_day(
        payload.order_id, payload.platform, datetime.now(UTC).date()
    )
    if existing is not None:
        repo.apply_status(existing, payload.status)
        if payload.cost_rub is not None:
            existing.cost_rub = payload.cost_rub
        if payload.note is not None:
            existing.note = payload.note
        repo.commit()
        repo.refresh(existing)
        return _to_out(existing, order.title)
    row = repo.create(
        order_id=payload.order_id,
        platform=payload.platform,
        cost_rub=payload.cost_rub,
        status=payload.status,
        note=payload.note,
    )
    repo.apply_status(row, payload.status)
    repo.commit()
    repo.refresh(row)
    return _to_out(row, order.title)


@router.patch("/{response_id}", response_model=ResponseOut, summary="Обновить статус отклика")
def update_response(response_id: int, payload: dict, session=Depends(get_session)) -> ResponseOut:
    repo = ResponseRepository(session)
    row = repo.get(response_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Отклик #{response_id} не найден")
    status = str(payload.get("status", row.status))
    if status not in STATUSES:
        raise HTTPException(
            status_code=422, detail=f"Недопустимый статус: допустимо {', '.join(STATUSES)}"
        )
    repo.apply_status(row, status)
    if "cost_rub" in payload and payload["cost_rub"] is not None:
        row.cost_rub = float(payload["cost_rub"])
    repo.commit()
    repo.refresh(row)
    order = repo.order(row.order_id)
    return _to_out(row, order.title if order else "(заказ удалён)")


@router.get("/funnel", response_model=FunnelOut, summary="Воронка: цена одного найма")
def responses_funnel(session=Depends(get_session)) -> FunnelOut:
    repo = ResponseRepository(session)
    rows = repo.all_rows()
    money = repo.order_money()
    stats = funnel(
        [
            {"status": row.status, "cost_rub": row.cost_rub, "money": money.get(row.order_id, 0.0)}
            for row in rows
        ]
    )
    return FunnelOut(
        sent=stats.sent,
        replied=stats.replied,
        hired=stats.hired,
        declined=stats.declined,
        silent=stats.silent,
        cost=round(stats.cost, 2),
        hired_money=round(stats.hired_money, 2),
        reply_rate=stats.reply_rate,
        hire_rate=stats.hire_rate,
        cost_per_hire=stats.cost_per_hire,
        cost_per_sent=stats.cost_per_sent,
    )
