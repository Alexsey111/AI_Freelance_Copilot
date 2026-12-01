"""Приёмка этапа 6: журнал, отчёт руководителю, алерты.

Что доказывается:

* числа отчёта **совпадают с SQL** по той же базе — не «примерно», а до последней заявки;
* период — полуинтервал: соседние отчёты не считают одну заявку дважды;
* «потеряно» — это созданные, но не разобранные заявки старше SLA;
* журнал выгружается в CSV (Excel открывает: BOM и `;`) и в XLSX (файл читается обратно);
* письмо уходит через SMTP с текстом и HTML, пароль в тексте ошибки не появляется;
* алерты срабатывают на четыре причины и молчат, когда всё в порядке.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.domain.alerts import collect, disk_low, idle, migration_pending, provider_failing
from app.infrastructure.database.models import AnalysisModel, OrderModel
from app.infrastructure.database.repositories.report_repository import ReportRepository
from app.infrastructure.health_probe import analysis_pulse, disk_free_percent, pending_orders
from app.infrastructure.mail import MailError, SmtpSender, SmtpSettings
from app.main import create_app
from tests.auth_helpers import login


def _make_order(client, sample_payload, *, title="Заявка"):
    payload = {**sample_payload, "title": f"{title} {datetime.now(UTC).timestamp()}"}
    response = client.post("/api/v1/orders", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["id"]


# --- числа отчёта -------------------------------------------------------


def test_summary_matches_the_same_sql(client, sample_payload, app):
    ids = [_make_order(client, sample_payload, title="Первая") for _ in range(3)]
    client.post(f"/api/v1/orders/{ids[0]}/analyze", json={})
    client.post(f"/api/v1/orders/{ids[1]}/analyze", json={})

    response = client.get("/api/v1/reports/summary?days=7")
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    session = app.state.database.new_session()
    try:
        total = session.execute(select(func.count(OrderModel.id))).scalar()
        analysed = session.execute(
            select(func.count(func.distinct(AnalysisModel.order_id)))
        ).scalar()
        failed = session.execute(
            select(func.count(AnalysisModel.id)).where(AnalysisModel.error.is_not(None))
        ).scalar()
    finally:
        session.close()

    assert data["received"] == total == 3
    assert data["processed"] == analysed == 2
    assert data["failed"] == failed == 0
    # Средний ответ посчитан по двум разобранным заявкам и не отрицателен.
    assert data["avg_response_hours"] is not None and data["avg_response_hours"] >= 0


def test_summary_period_is_half_open(client, sample_payload, app):
    _make_order(client, sample_payload)
    now = datetime.now(UTC)
    session = app.state.database.new_session()
    try:
        stats = ReportRepository(session).summary(now + timedelta(minutes=1), now + timedelta(days=1))
    finally:
        session.close()
    assert stats.received == 0, "заявка вне периода не должна попадать в отчёт"


def test_lost_counts_orders_older_than_sla_without_analysis(client, sample_payload, app):
    _make_order(client, sample_payload)
    session = app.state.database.new_session()
    try:
        # Сдвигаем заявку в прошлое: она ждёт разбора дольше SLA.
        model = session.execute(select(OrderModel)).scalars().first()
        model.created_at = datetime.now(UTC) - timedelta(hours=10)
        session.commit()
        stats = ReportRepository(session).summary(
            datetime.now(UTC) - timedelta(days=1), datetime.now(UTC) + timedelta(minutes=1), sla_hours=4
        )
    finally:
        session.close()
    assert stats.received == 1
    assert stats.lost == 1, "заявка 10 часов без разбора при SLA 4 ч — потеряна"


def test_channels_are_counted_separately(client, sample_payload):
    _make_order(client, sample_payload)
    response = client.post(
        "/api/v1/orders",
        json={**sample_payload, "source": "telegram", "external_id": "tg-1-1"},
    )
    assert response.status_code == 201, response.text
    data = client.get("/api/v1/reports/summary?days=7").json()["data"]
    assert data["by_channel"].get("manual") == 1
    assert data["by_channel"].get("telegram") == 1


def test_summary_rejects_broken_period(client):
    assert client.get("/api/v1/reports/summary?from=вчера").status_code == 422
    assert client.get("/api/v1/reports/summary?from=2026-12-02&to=2026-12-01").status_code == 422


# --- выгрузка журнала ---------------------------------------------------


def test_journal_csv_opens_in_excel(client, sample_payload):
    _make_order(client, sample_payload, title="Счёт за март")
    response = client.get("/api/v1/reports/journal.csv?days=30")
    assert response.status_code == 200
    assert response.content.startswith(b"\xef\xbb\xbf"), "без BOM Excel покажет мусор вместо русских букв"
    text = response.content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text), delimiter=";"))
    assert len(rows) == 1
    assert rows[0]["title"].startswith("Счёт за март")
    assert "recommendation" in rows[0]


def test_journal_xlsx_can_be_read_back(client, sample_payload):
    from openpyxl import load_workbook

    _make_order(client, sample_payload, title="Акт сверки")
    response = client.get("/api/v1/reports/journal.xlsx?days=30")
    assert response.status_code == 200
    assert response.content[:2] == b"PK", "это не xlsx"
    book = load_workbook(io.BytesIO(response.content))
    sheet = book["Журнал"]
    header = [cell.value for cell in sheet[1]]
    assert header[0] == "id" and "title" in header
    titles = [row[header.index("title")] for row in sheet.iter_rows(min_row=2, values_only=True)]
    assert any("Акт сверки" in str(title) for title in titles)


# --- письмо руководителю ------------------------------------------------


class FakeSmtp:
    sent: list = []
    fail_auth = False

    def __init__(self, host, port, timeout=20, context=None):
        self.host, self.port = host, port

    def starttls(self, context=None):
        return None

    def login(self, user, password):
        if FakeSmtp.fail_auth:
            import smtplib

            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
        self.user = user

    def send_message(self, message):
        FakeSmtp.sent.append(message)

    def quit(self):
        return None


def test_smtp_sends_text_and_html():
    import app.infrastructure.mail.smtp as smtp_module

    FakeSmtp.sent = []
    FakeSmtp.fail_auth = False
    original = smtp_module.smtplib.SMTP
    smtp_module.smtplib.SMTP = FakeSmtp
    try:
        sender = SmtpSender(
            SmtpSettings(host="smtp.example", port=587, user="bot@example", password="secret")
        )
        sender.send("boss@example.com", "Отчёт", "текст отчёта", "<b>текст</b>")
    finally:
        smtp_module.smtplib.SMTP = original

    assert len(FakeSmtp.sent) == 1
    message = FakeSmtp.sent[0]
    assert message["To"] == "boss@example.com"
    assert message["From"] == "bot@example"
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert "текст отчёта" in body


def test_smtp_does_not_leak_password_on_bad_login():
    import app.infrastructure.mail.smtp as smtp_module

    FakeSmtp.fail_auth = True
    original = smtp_module.smtplib.SMTP
    smtp_module.smtplib.SMTP = FakeSmtp
    try:
        sender = SmtpSender(
            SmtpSettings(host="smtp.example", user="bot@example", password="super-secret-pass")
        )
        with pytest.raises(MailError) as exc:
            sender.send("boss@example.com", "Отчёт", "текст")
    finally:
        smtp_module.smtplib.SMTP = original
        FakeSmtp.fail_auth = False

    assert "super-secret-pass" not in str(exc.value)
    assert "не принял логин" in str(exc.value)


def test_send_report_route_requires_smtp_settings(client, sample_payload):
    _make_order(client, sample_payload)
    response = client.post("/api/v1/reports/send", json={"to": "boss@example.com", "days": 7})
    assert response.status_code == 503
    assert "SMTP_HOST" in response.json()["detail"]


def test_send_report_route_sends_mail(tmp_path, sample_payload):
    import app.infrastructure.mail.smtp as smtp_module

    FakeSmtp.sent = []
    original = smtp_module.smtplib.SMTP
    smtp_module.smtplib.SMTP = FakeSmtp
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{(tmp_path / 'mail.db').as_posix()}",
        llm_provider="mock",
        min_description_chars=40,
        smtp_host="smtp.example",
        smtp_port=587,
        smtp_user="bot@example",
        smtp_password="secret",
        smtp_tls=True,
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            login(client)
            _make_order(client, sample_payload)
            response = client.post(
                "/api/v1/reports/send", json={"to": "boss@example.com", "days": 7}
            )
            assert response.status_code == 200, response.text
            assert response.json()["sent"] is True
            data = response.json()["data"]
            assert data["received"] == 1
    finally:
        smtp_module.smtplib.SMTP = original
        app.state.database.dispose()

    assert len(FakeSmtp.sent) == 1
    message = FakeSmtp.sent[0]
    assert "Входящие заявки" in message["Subject"]
    assert "Пришло:" in message.get_body(preferencelist=("plain",)).get_content()


# --- алерты -------------------------------------------------------------


def test_provider_alert_only_after_error_following_success():
    now = datetime.now(UTC)
    assert provider_failing(last_ok_at=now, last_error_at=None) is None
    assert provider_failing(last_ok_at=now, last_error_at=now - timedelta(minutes=5)) is None
    alert = provider_failing(
        last_ok_at=now - timedelta(hours=1), last_error_at=now, last_error="timeout"
    )
    assert alert is not None and alert.is_critical
    assert "timeout" in alert.detail


def test_idle_alert_needs_pending_orders_and_silence():
    now = datetime.now(UTC)
    assert idle(pending=0, last_ok_at=now - timedelta(hours=5), now=now) is None
    assert idle(pending=3, last_ok_at=now - timedelta(minutes=10), now=now) is None
    alert = idle(pending=3, last_ok_at=now - timedelta(hours=2), now=now)
    assert alert is not None and alert.severity == "warning"
    assert "3 заявок" in alert.detail


def test_disk_and_migration_alerts():
    assert disk_low(50.0, "/data") is None
    low = disk_low(4.2, "/data")
    assert low is not None and low.is_critical and "4.2" in low.detail
    assert migration_pending([]) is None
    pending = migration_pending(["0017_x"])
    assert pending is not None and "0017_x" in pending.detail


def test_collect_puts_critical_first_and_is_empty_when_healthy():
    now = datetime.now(UTC)
    healthy = collect(last_ok_at=now, pending=0, disk_free_percent=40.0)
    assert healthy == []
    alerts = collect(
        last_ok_at=now - timedelta(hours=3),
        last_error_at=now,
        last_error="500",
        pending=5,
        disk_free_percent=3.0,
        migration_pending_versions=["0017_x"],
        now=now,
    )
    assert alerts[0].is_critical
    assert {item.code for item in alerts} >= {"provider_failing", "disk", "migration", "idle"}


def test_probes_read_the_live_database(client, sample_payload, app):
    ids = [_make_order(client, sample_payload) for _ in range(2)]
    client.post(f"/api/v1/orders/{ids[0]}/analyze", json={})

    session = app.state.database.new_session()
    try:
        pulse = analysis_pulse(session)
        assert pulse.last_ok_at is not None
        assert pulse.last_error_at is None
        # Вторая заявка моложе SLA — «ждут» ещё нет.
        assert pending_orders(session, sla_hours=4) == 0
    finally:
        session.close()
    assert disk_free_percent(".") is not None
