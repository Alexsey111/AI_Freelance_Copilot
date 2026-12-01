"""Приёмка почты и формы (этап 5).

Два канала, одна проверка: заявка появляется один раз, с полным телом, и повтор не создаёт дубль.
Плюс то, что ломается на живых письмах: кодировки заголовков, HTML без текстовой части,
ветка ответов, вложения.
"""

from __future__ import annotations

import json
from email.message import EmailMessage as PyEmail
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.routes.ingest import sign_body
from app.config import Settings
from app.domain.ingest import ingest_email
from app.infrastructure.database.database import Database
from app.infrastructure.database.repositories import OrderRepository
from app.infrastructure.sources.email import EmailError, EmailSource, html_to_text, parse_message
from app.main import create_app
from tests.auth_helpers import login


def _raw_email(
    *,
    message_id: str,
    subject: str,
    sender: str = "Иван Петров <ivan@example.com>",
    body: str = "Прошу выставить счёт за март по договору 14/22.",
    references: str | None = None,
    in_reply_to: str | None = None,
    attachment: tuple[str, bytes] | None = None,
    html_only: bool = False,
) -> bytes:
    message = PyEmail()
    message["Message-ID"] = message_id
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = "info@company.ru"
    message["Date"] = "Mon, 01 Dec 2026 10:00:00 +0700"
    if references:
        message["References"] = references
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    if html_only:
        message.set_content("<p>Прошу <b>счёт</b> за март&nbsp;по договору.</p>", subtype="html")
    else:
        message.set_content(body)
    if attachment:
        name, payload = attachment
        message.add_attachment(payload, maintype="application", subtype="pdf", filename=name)
    return message.as_bytes()


# --- разбор письма ------------------------------------------------------


def test_plain_letter_becomes_order_with_full_body():
    message = parse_message(_raw_email(message_id="<a@1>", subject="Счёт за март"))
    order = message.to_order()

    assert order.title == "Счёт за март"
    assert "договору 14/22" in order.description
    assert order.source == "email"
    assert order.client_name == "ivan@example.com"
    assert order.attributes["channel"] == "email"


def test_html_only_letter_is_readable_not_tags():
    message = parse_message(_raw_email(message_id="<b@1>", subject="HTML", html_only=True))
    assert "<b>" not in message.body
    assert "счёт" in message.body
    assert "&nbsp;" not in message.body


def test_encoded_subject_is_decoded():
    raw = _raw_email(message_id="<c@1>", subject="Счёт")
    raw = raw.replace("Subject: Счёт".encode(), b"Subject: =?UTF-8?B?0KHRh9GR0YI=?=")
    assert "Счёт" in parse_message(raw).subject


def test_attachment_is_listed_and_saved(tmp_path):
    raw = _raw_email(
        message_id="<d@1>", subject="Акт", attachment=("акт.pdf", b"%PDF-1.4 test")
    )
    message = parse_message(raw)
    assert len(message.attachments) == 1
    assert message.attachments[0].filename == "акт.pdf"
    assert message.attachments[0].size == len(b"%PDF-1.4 test")

    order_id_dir = tmp_path / "order"
    from app.infrastructure.sources.email import save_attachments

    saved = save_attachments(message, order_id_dir)
    assert saved[0]["saved"] is True
    assert Path(saved[0]["path"]).read_bytes() == b"%PDF-1.4 test"


def test_reply_shares_thread_key_of_root():
    root = parse_message(_raw_email(message_id="<root@1>", subject="Счёт"))
    reply = parse_message(
        _raw_email(
            message_id="<reply@1>",
            subject="Re: Счёт",
            references="<root@1>",
            in_reply_to="<root@1>",
            body="Дополняю: реквизиты не менялись.",
        )
    )
    assert reply.thread_key == root.thread_key == "<root@1>"
    assert reply.external_id == root.external_id


def test_letter_without_message_id_still_gets_stable_key():
    raw = _raw_email(message_id="<x@1>", subject="Без идентификатора")
    lines = [line for line in raw.split(b"\n") if not line.startswith(b"Message-ID:")]
    stripped = b"\n".join(lines)
    first = parse_message(stripped)
    second = parse_message(stripped)
    assert first.message_id.startswith("<sha-")
    assert first.message_id == second.message_id


def test_html_to_text_keeps_words_and_drops_tags():
    text = html_to_text("<div>Первая<br>строка &amp; вторая</div>")
    assert "Первая" in text and "вторая" in text
    assert "<div>" not in text


# --- приём: ветка и дубли ----------------------------------------------


@pytest.fixture()
def repo(tmp_path):
    database = Database(f"sqlite:///{(tmp_path / 'mail.db').as_posix()}")
    database.create_all()
    session = database.new_session()
    try:
        yield OrderRepository(session), session
    finally:
        database.dispose()


def test_reply_appends_body_to_the_same_order(repo):
    orders, session = repo
    root = ingest_email(orders, parse_message(_raw_email(message_id="<r@1>", subject="Счёт за март")))
    session.commit()
    reply = ingest_email(
        orders,
        parse_message(
            _raw_email(
                message_id="<r@2>",
                subject="Re: Счёт за март",
                references="<r@1>",
                body="Уточнение: нужен счёт на другую организацию.",
            )
        ),
    )
    session.commit()

    assert reply.created is False
    assert reply.order.id == root.order.id
    assert "реквизиты" in reply.order.description or "счёт на другую" in reply.order.description
    assert "договору 14/22" in reply.order.description, "тело первого письма потерялось"
    assert orders.count_all() == 1


def test_same_letter_delivered_twice_does_not_duplicate(repo):
    orders, session = repo
    raw = _raw_email(message_id="<dup@1>", subject="Счёт")
    first = ingest_email(orders, parse_message(raw))
    second = ingest_email(orders, parse_message(raw))
    session.commit()

    assert first.created is True
    assert second.created is False
    assert second.body_appended is False, "повторная доставка не должна дописывать тело"
    assert orders.count_all() == 1


def test_thread_of_three_letters_stays_one_order(repo):
    orders, session = repo
    ingest_email(orders, parse_message(_raw_email(message_id="<t@1>", subject="Заявка")))
    ingest_email(
        orders,
        parse_message(
            _raw_email(message_id="<t@2>", subject="Re: Заявка", references="<t@1>", body="Первое уточнение")
        ),
    )
    result = ingest_email(
        orders,
        parse_message(
            _raw_email(message_id="<t@3>", subject="Re: Заявка", references="<t@1>", body="Второе уточнение")
        ),
    )
    session.commit()

    assert orders.count_all() == 1
    assert "Первое уточнение" in result.order.description
    assert "Второе уточнение" in result.order.description


def test_mailbox_error_is_named_channel_error():
    with pytest.raises(EmailError) as exc:
        EmailSource("", "", "").poll()
    assert "EMAIL_HOST" in str(exc.value)


def test_mailbox_login_failure_is_channel_error():
    class Refuse:
        def __init__(self, host, port):
            pass

        def login(self, user, password):
            raise OSError("authentication failed")

    with pytest.raises(EmailError) as exc:
        EmailSource("imap.example", "u", "p", imap_factory=Refuse).poll()
    assert "недоступен" in str(exc.value)


# --- форма с подписью ---------------------------------------------------


@pytest.fixture()
def form_client(tmp_path):
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{(tmp_path / 'form.db').as_posix()}",
        llm_provider="mock",
        form_secret="test-secret",
        min_description_chars=40,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        login(client)
        yield client


def _post_form(client, payload: dict, *, request_id: str = "req-1", secret: str = "test-secret"):
    body = json.dumps(payload).encode("utf-8")
    return client.post(
        "/api/v1/ingest/form",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Signature": sign_body(secret, body),
            "X-Request-Id": request_id,
        },
    )


def test_form_creates_order(form_client):
    response = _post_form(
        form_client,
        {"name": "ООО «Ромашка»", "contact": "+7 999", "message": "Нужен счёт за март, сумма 48000"},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["created"] is True and data["order_id"] > 0


def test_form_requires_signature(form_client):
    body = json.dumps({"message": "текст"}).encode()
    response = form_client.post(
        "/api/v1/ingest/form",
        content=body,
        headers={"Content-Type": "application/json", "X-Request-Id": "x"},
    )
    assert response.status_code == 401


def test_form_rejects_wrong_secret(form_client):
    response = _post_form(form_client, {"message": "текст"}, secret="другой-секрет")
    assert response.status_code == 401


def test_form_requires_request_id(form_client):
    body = json.dumps({"message": "текст"}).encode()
    response = form_client.post(
        "/api/v1/ingest/form",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Signature": sign_body("test-secret", body),
        },
    )
    assert response.status_code == 422
    assert "X-Request-Id" in response.json()["detail"]


def test_form_is_idempotent_by_request_id(form_client):
    payload = {"name": "ИП Кузнецов", "message": "Сломался отчёт, нужна помощь сегодня"}
    first = _post_form(form_client, payload, request_id="same-1")
    second = _post_form(form_client, payload, request_id="same-1")
    assert first.json()["created"] is True
    assert second.json()["created"] is False
    assert first.json()["order_id"] == second.json()["order_id"]


def test_form_without_secret_is_disabled(tmp_path):
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{(tmp_path / 'nosecret.db').as_posix()}",
        llm_provider="mock",
        form_secret="",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        login(client)
        body = json.dumps({"message": "текст"}).encode()
        response = client.post(
            "/api/v1/ingest/form",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Signature": "sha256=00",
                "X-Request-Id": "x",
            },
        )
    assert response.status_code == 503
    assert "FORM_SECRET" in response.json()["detail"]


def test_form_rejects_empty_message(form_client):
    response = _post_form(form_client, {"name": "Кто-то", "message": "   "})
    assert response.status_code == 422


# --- сумма из текста ----------------------------------------------------


def test_amount_is_taken_from_letter_when_it_is_there():
    from app.domain.amounts import extract_amount

    assert extract_amount("Прошу выставить счёт, сумма 48000.") == 48000
    assert extract_amount("Бюджет 48 000 ₽, срок 2 недели") == 48000
    assert extract_amount("стоимость работ — 12 500 руб") == 12500
    assert extract_amount("оплата 35 тыс рублей") == 35000


def test_amount_is_not_invented_from_numbers_without_money():
    from app.domain.amounts import extract_amount

    assert extract_amount("договор 14/22, ИНН 7701234567") is None
    assert extract_amount("перезвоните после 15:00") is None
    assert extract_amount("") is None


def test_letter_gets_structured_amount_and_can_be_accepted():
    message = parse_message(
        _raw_email(message_id="<m@1>", subject="Счёт", body="Прошу счёт за март, сумма 48000 рублей.")
    )
    order = message.to_order()
    assert order.budget_min == 48000
    assert order.attributes["amount"] == 48000


def test_api_accepts_channels_it_creates_itself(client, sample_payload):
    """Источники каналов должны быть допустимы в API.

    Иначе заявка, принятая почтой или формой, существует в базе, но её нельзя ни создать,
    ни воспроизвести через API — а отчёт по каналам показывает то, чего API не умеет.
    """
    for source in ("email", "form"):
        response = client.post(
            "/api/v1/orders",
            json={**sample_payload, "source": source, "external_id": f"{source}-1"},
        )
        assert response.status_code == 201, f"{source}: {response.text}"
