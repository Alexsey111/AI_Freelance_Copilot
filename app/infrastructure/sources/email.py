"""Почта как канал заявок: опрос ящика (IMAP) и сохранение вложений.

Разбор письма переехал в домен (`app/domain/email_parser.py`): что считать темой, где тело и как
склеить ветку — правило домена, а не деталь почтового сервера. Здесь остаётся сеть и диск,
имена реэкспортируются, чтобы адаптеры и CLI не меняли импорты.
"""

from __future__ import annotations

import contextlib
import imaplib
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from app.domain.email_parser import (  # noqa: F401 - реэкспорт для адаптеров и тестов
    BODY_LIMIT,
    TITLE_LIMIT,
    Attachment,
    EmailMessage,
    html_to_text,
    parse_message,
)

logger = logging.getLogger(__name__)


class EmailError(RuntimeError):
    """Почтовый ящик отказал: ошибка канала, а не письма."""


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
