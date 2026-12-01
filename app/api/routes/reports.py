"""Экран отчётов и журнала: числа, выгрузка, письмо руководителю (этап 6).

Почему это API, а не «пусть смотрят в SQL»: руководитель не открывает SQL. Три вещи, которые
он делает с системой: смотрит числа за период, выгружает журнал в Excel и раз в неделю получает
письмо. Всё три — здесь.

Границы:
* период — днями или `from`/`to`; по умолчанию последние 7 дней;
* выгрузка идёт из базы напрямую по `ORDER BY created_at`, а не из кешей: цифры в письме
  и в файле обязаны совпадать, иначе отчёту не верят;
* отправка письма — только по явному адресу из запроса (`to`), без «разослать всем»: это
  внутренний инструмент, а не рассылка.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.dependencies import get_app_settings, get_session
from app.config import Settings
from app.infrastructure.database.repositories.report_repository import (
    COLUMNS,
    ReportRepository,
    journal_rows,
    render_html,
    render_text,
)
from app.infrastructure.mail import MailError, SmtpSender, SmtpSettings

router = APIRouter(prefix="/reports", tags=["reports"])

def _period(from_date: str | None, to_date: str | None, days: int) -> tuple[datetime, datetime]:
    until = datetime.now(UTC)
    if to_date:
        try:
            until = datetime.fromisoformat(to_date).replace(tzinfo=UTC)
        except ValueError:
            raise HTTPException(status_code=422, detail="to: ожидается дата ISO, например 2026-12-01") from None
    if from_date:
        try:
            since = datetime.fromisoformat(from_date).replace(tzinfo=UTC)
        except ValueError:
            raise HTTPException(status_code=422, detail="from: ожидается дата ISO, например 2026-11-24") from None
    else:
        since = until - timedelta(days=max(1, days))
    if since >= until:
        raise HTTPException(status_code=422, detail="Начало периода позже конца")
    return since, until


@router.get("/summary", summary="Числа за период (для экрана и письма)")
def summary(
    days: int = Query(default=7, ge=1, le=365),
    from_date: str | None = Query(default=None, alias="from"),
    to_date: str | None = Query(default=None, alias="to"),
    sla_hours: int = Query(default=4, ge=1, le=168),
    session: Session = Depends(get_session),
):
    since, until = _period(from_date, to_date, days)
    stats = ReportRepository(session).summary(since, until, sla_hours=sla_hours)
    return {"data": stats.as_dict(), "text": render_text(stats)}


class SendReportRequest(BaseModel):
    to: str = Field(min_length=5, max_length=200)
    days: int = Field(default=7, ge=1, le=365)
    sla_hours: int = Field(default=4, ge=1, le=168)


@router.post("/send", summary="Отправить отчёт руководителю письмом")
def send_report(
    payload: SendReportRequest,
    settings: Settings = Depends(get_app_settings),
    session: Session = Depends(get_session),
):
    smtp = SmtpSettings.from_settings(settings)
    if not smtp.configured:
        raise HTTPException(
            status_code=503,
            detail="Отправка не настроена: задайте SMTP_HOST, SMTP_USER, SMTP_PASSWORD",
        )
    since, until = _period(None, None, payload.days)
    stats = ReportRepository(session).summary(since, until, sla_hours=payload.sla_hours)
    subject = f"Входящие заявки: {since:%d.%m} — {until:%d.%m}"
    try:
        SmtpSender(smtp).send(payload.to, subject, render_text(stats), render_html(stats))
    except MailError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"sent": True, "to": payload.to, "data": stats.as_dict()}


def _journal_rows(session: Session, since: datetime, until: datetime) -> list[dict]:
    return journal_rows(session, since, until)


@router.get("/journal", summary="Журнал заявок за период (JSON для экрана)")
def journal(
    days: int = Query(default=30, ge=1, le=365),
    from_date: str | None = Query(default=None, alias="from"),
    to_date: str | None = Query(default=None, alias="to"),
    session: Session = Depends(get_session),
):
    since, until = _period(from_date, to_date, days)
    rows = journal_rows(session, since, until)
    return {"data": rows, "columns": COLUMNS, "count": len(rows)}


@router.get("/journal.csv", summary="Журнал заявок за период в CSV (Excel открывает)")
def journal_csv(
    days: int = Query(default=30, ge=1, le=365),
    from_date: str | None = Query(default=None, alias="from"),
    to_date: str | None = Query(default=None, alias="to"),
    session: Session = Depends(get_session),
):
    since, until = _period(from_date, to_date, days)
    rows = _journal_rows(session, since, until)
    buffer = io.StringIO()
    # BOM: без него Excel в русской локали читает UTF-8 как мусор.
    buffer.write("\ufeff")
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, delimiter=";")
    writer.writeheader()
    writer.writerows(rows)
    filename = f"journal-{since:%Y%m%d}-{until:%Y%m%d}.csv"
    return Response(
        content=buffer.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/journal.xlsx", summary="Журнал заявок за период в Excel")
def journal_xlsx(
    days: int = Query(default=30, ge=1, le=365),
    from_date: str | None = Query(default=None, alias="from"),
    to_date: str | None = Query(default=None, alias="to"),
    session: Session = Depends(get_session),
):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:  # pragma: no cover - зависимость есть, но продукт не должен падать
        raise HTTPException(
            status_code=503, detail="Выгрузка Excel недоступна: модуль openpyxl не установлен"
        ) from None
    since, until = _period(from_date, to_date, days)
    rows = _journal_rows(session, since, until)
    book = Workbook()
    sheet = book.active if book.active is not None else book.create_sheet("Журнал")
    sheet.title = "Журнал"
    sheet.append([name for name in COLUMNS])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        sheet.append([row[name] for name in COLUMNS])
    sheet.freeze_panes = "A2"
    for letter, width in zip("ABCDEFGHIJKL", (6, 20, 12, 50, 24, 14, 12, 16, 14, 12, 30, 10), strict=False):
        sheet.column_dimensions[letter].width = width
    buffer = io.BytesIO()
    book.save(buffer)
    filename = f"journal-{since:%Y%m%d}-{until:%Y%m%d}.xlsx"
    return Response(
        content=buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
