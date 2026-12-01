"""Почта как канал заявок: письмо (и ответ в ветке) превращается в обращение.

Почему почта — условие входа, а не «ещё один канал»: у компании заявки живут на `info@`,
и пока система их не видит, она разбирает только то, что человек вручную скопировал.

Что здесь важно и почему сделано именно так:

* **ключ заявки — корень ветки**, а не `Message-ID` письма. Ответ клиента в той же ветке
  не должен создавать вторую заявку: он дописывает тело к первой. Корень ветки —
  первый `Message-ID` из `References` (или `In-Reply-To`, если ссылок нет);
* **повторная доставка того же письма** (тот же `Message-ID`) не создаёт дубль: ключ
  заявки уже есть, тело просто не дописывается дважды — проверяется хеш тела;
* **HTML не теряется и не льётся тегами**: текстовая часть берётся как есть, из HTML
  вырезаются теги, `&nbsp;` и прочие сущности разворачиваются;
* **вложения сохраняются на диск, в базу — только опись** (имя, размер, sha256): бинарь
  в SQLite раздувает базу и ломает бэкап, а описи хватает, чтобы доказать получение;
* **кодировки**: `MIME`-заголовки декодируются (`=?UTF-8?B?...?=`), иначе тема письма
  приходит как мусор — на живых письмах это правило, а не край.

Сеть (IMAP) вынесена в `imaplib` и вызывается только в `poll`; разбор письма — чистая
функция от байтов, поэтому тесты не поднимают почтовый сервер.
"""

from __future__ import annotations

import contextlib
import hashlib
import imaplib
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from pathlib import Path

from app.domain.amounts import extract_amount
from app.domain.models.order import Order

logger = logging.getLogger(__name__)

BODY_LIMIT = 20000
TITLE_LIMIT = 120
# Теги вырезаем грубо: это не парсер HTML, а защита от «письмо целиком в тегах».
_TAG = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"[ \t\u00a0]+")


class EmailError(RuntimeError):
    """Почтовый ящик отказал: ошибка канала, а не письма."""


@dataclass(frozen=True, slots=True)
class Attachment:
    filename: str
    size: int
    sha256: str
    content: bytes = b""

    def as_dict(self) -> dict:
        return {"filename": self.filename, "size": self.size, "sha256": self.sha256}


@dataclass(slots=True)
class EmailMessage:
    message_id: str
    subject: str
    sender: str
    body: str
    thread_key: str
    received_at: datetime | None = None
    attachments: list[Attachment] = field(default_factory=list)

    @property
    def external_id(self) -> str:
        """Ключ заявки: корень ветки, чтобы ответ не становился новой заявкой."""
        return self.thread_key

    def to_order(self) -> Order:
        amount = extract_amount(self.body)
        return Order(
            title=(self.subject or "(без темы)")[:TITLE_LIMIT],
            description=self.body[:BODY_LIMIT],
            client_name=self.sender or None,
            budget_min=amount,
            source="email",
            external_id=self.external_id,
            attributes={
                "client": self.sender or "",
                "channel": "email",
                "request_type": "письмо",
                "urgency": "обычная",
                "amount": amount,
                "thread_key": self.thread_key,
                "message_ids": [self.message_id],
                "attachments": [item.as_dict() for item in self.attachments],
            },
        )


def _decode(value: str | None) -> str:
    if not value:
        return ""
    return str(value)


def html_to_text(html: str) -> str:
    """HTML-письмо -> читаемый текст: теги, сущности и пустые строки."""
    text = _TAG.sub(" ", html or "")
    text = unescape(text)
    text = _SPACES.sub(" ", text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _part_text(part: Message) -> str:
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:  # неизвестная кодировка в заголовке части
        return payload.decode("utf-8", errors="replace")


def _body_of(message: Message) -> str:
    """Тело письма: текстовая часть, иначе вычищенный HTML."""
    html_fallback = ""
    for part in message.walk():
        if part.is_multipart():
            continue
        content_type = part.get_content_type()
        disposition = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disposition:
            continue
        if content_type == "text/plain":
            return _part_text(part).strip()
        if content_type == "text/html" and not html_fallback:
            html_fallback = html_to_text(_part_text(part))
    return html_fallback.strip()


def _attachments_of(message: Message) -> list[Attachment]:
    items: list[Attachment] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        filename = part.get_filename()
        if "attachment" not in disposition and not filename:
            continue
        if not filename:
            continue
        content = part.get_payload(decode=True) or b""
        items.append(
            Attachment(
                filename=str(filename)[:200],
                size=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
                content=content,
            )
        )
    return items


def _thread_key(message: Message, message_id: str) -> str:
    """Корень ветки: первый `Message-ID` из `References`, иначе `In-Reply-To`, иначе свой."""
    references = (message.get("References") or "").strip()
    if references:
        first = references.split()[0].strip()
        if first:
            return first
    in_reply_to = (message.get("In-Reply-To") or "").strip()
    if in_reply_to:
        return in_reply_to.split()[0].strip()
    return message_id


def parse_message(raw: bytes) -> EmailMessage:
    """Байты письма -> заявка. Чистая функция: сеть не нужна, тесты не поднимают сервер."""
    message = message_from_bytes(raw, policy=policy.default)
    message_id = (message.get("Message-ID") or message.get("Message-Id") or "").strip()
    if not message_id:
        # Без Message-ID ветку не построить: ключом становится хеш заголовков и тела.
        message_id = "<sha-" + hashlib.sha256(raw).hexdigest()[:16] + ">"
    subject = str(message.get("Subject") or "").strip()
    sender = parseaddr(str(message.get("From") or ""))[1] or str(message.get("From") or "")
    received = None
    if message.get("Date"):
        try:
            received = parsedate_to_datetime(str(message.get("Date")))
        except (TypeError, ValueError):
            received = None
    return EmailMessage(
        message_id=message_id,
        subject=subject,
        sender=sender,
        body=_body_of(message),
        thread_key=_thread_key(message, message_id),
        received_at=received,
        attachments=_attachments_of(message),
    )


def save_attachments(message: EmailMessage, directory: Path) -> list[dict]:
    """Сохранить вложения рядом с данными и вернуть опись для заявки."""
    if not message.attachments:
        return []
    directory.mkdir(parents=True, exist_ok=True)
    saved: list[dict] = []
    for item in message.attachments:
        safe_name = re.sub(r"[^\w.\- ()\[\]]+", "_", item.filename).strip() or "file"
        target = directory / f"{item.sha256[:8]}-{safe_name}"
        try:
            target.write_bytes(item.content)
        except OSError as exc:
            logger.warning("вложение %s не сохранено: %s", safe_name, exc)
            saved.append({**item.as_dict(), "saved": False})
            continue
        saved.append({**item.as_dict(), "saved": True, "path": str(target)})
    return saved


class EmailSource:
    """Опрос ящика по IMAP. Логин — адрес и пароль приложения (Яндекс/Mail.ru).

    OAuth2 (Microsoft 365 / Google) здесь сознательно не реализован: он требует
    регистрации приложения и согласия админа тенанта, то есть отдельной работы с заказчиком.
    """

    name = "email"

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        *,
        port: int = 993,
        folder: str = "INBOX",
        imap_factory=None,
    ) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.folder = folder
        self._imap_factory = imap_factory or imaplib.IMAP4_SSL

    def poll(self, limit: int = 20, *, mark_seen: bool = True) -> list[EmailMessage]:
        """Прочитать новые письма. Ошибку ящика отдаём как `EmailError`, а не трейсбеком."""
        if not (self.host and self.user and self.password):
            raise EmailError("не заданы хост/логин/пароль почты: EMAIL_HOST, EMAIL_USER, EMAIL_PASSWORD")
        try:
            client = self._imap_factory(self.host, self.port)
            client.login(self.user, self.password)
        except Exception as exc:  # noqa: BLE001 - сеть/логин: одна ошибка канала
            raise EmailError(f"почтовый ящик недоступен: {exc}") from exc
        try:
            client.select(self.folder)
            status, data = client.search(None, "UNSEEN")
            if status != "OK":
                raise EmailError(f"поиск писем не удался: {status}")
            ids = (data[0] or b"").split()[-limit:]
            messages: list[EmailMessage] = []
            for mail_id in ids:
                status, payload = client.fetch(mail_id, "(RFC822)")
                if status != "OK" or not payload:
                    continue
                raw = next((part[1] for part in payload if isinstance(part, tuple)), None)
                if not raw:
                    continue
                try:
                    messages.append(parse_message(raw))
                except Exception:  # noqa: BLE001 - одно битое письмо не рушит пачку
                    logger.warning("письмо %r не разобрано", mail_id, exc_info=True)
                if mark_seen:
                    client.store(mail_id, "+FLAGS", "\\Seen")
            return messages
        finally:
            # Логаут не должен маскировать основную ошибку: закрываем тихо.
            with contextlib.suppress(Exception):
                client.logout()


def received_now() -> datetime:
    return datetime.now(UTC)
