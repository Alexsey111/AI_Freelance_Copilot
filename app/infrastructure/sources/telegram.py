"""Telegram как канал заявок: сообщение в чате становится обращением.

Почему Telegram, а не только почта: канал не требует OAuth, согласований у ИБ и админа
тенанта — бот заводится за пять минут, и фраза «заявка пришла сама» становится правдой.
У заказчика такого канала часто нет вовсе, поэтому он и продаётся первым.

Что здесь важно:
* **идемпотентность** — ключ заявки `tg-<chat>-<message>`, повторный опрос того же
  сообщения не создаёт вторую заявку (offset двигается, но сеть может повторить ответ);
* **проверяемость** — `poll` возвращает и сообщения, и следующий offset: без второго
  значения опрос после сбоя начинается с начала и приносит старые сообщения;
* **без сети в тестах** — HTTP вынесен в `fetch_json`, поэтому тест подменяет один вызов,
  а не поднимает сервер.

Токен не хранится в коде и не печатается в логах: только из настроек/переменной окружения.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from app.domain.amounts import extract_amount
from app.domain.models.order import Order

logger = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
TITLE_LIMIT = 120


class TelegramError(RuntimeError):
    """Telegram отказал: ошибка канала, а не обращений."""


@dataclass(slots=True)
class TelegramMessage:
    chat_id: int | str
    message_id: int
    text: str
    author: str = ""
    chat_title: str = ""
    date: int | None = None

    @property
    def external_id(self) -> str:
        return f"tg-{self.chat_id}-{self.message_id}"

    def to_order(self) -> Order:
        """Сообщение -> доменная заявка. Тема — первая строка, тело — весь текст."""
        lines = [line.strip() for line in (self.text or "").splitlines() if line.strip()]
        title = (lines[0] if lines else "(без текста)")[:TITLE_LIMIT]
        client = self.chat_title or self.author or str(self.chat_id)
        amount = extract_amount(self.text or "")
        return Order(
            title=title,
            description=self.text or "",
            client_name=client,
            budget_min=amount,
            source="telegram",
            external_id=self.external_id,
            attributes={
                "client": client,
                "channel": "telegram",
                "request_type": "обращение",
                "urgency": "обычная",
                "amount": amount,
            },
        )


@dataclass(slots=True)
class TelegramPoll:
    messages: list[TelegramMessage] = field(default_factory=list)
    next_offset: int | None = None
    raw_count: int = 0


def extract_messages(updates: list[dict]) -> list[TelegramMessage]:
    """Разобрать ответ `getUpdates`. Сообщения без текста (стикеры, фото) пропускаем.

    Пропуск не молчаливый: счётчик `raw_count` показывает, сколько апдейтов было —
    иначе «заявок нет» и «бот не видит чат» выглядят одинаково.
    """
    messages: list[TelegramMessage] = []
    for update in updates or []:
        message = update.get("message") or update.get("channel_post") or {}
        text = message.get("text")
        if not text:
            continue
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        author = " ".join(
            part for part in (sender.get("first_name"), sender.get("last_name")) if part
        ) or (sender.get("username") or "")
        messages.append(
            TelegramMessage(
                chat_id=chat.get("id", ""),
                message_id=message.get("message_id", 0),
                text=text,
                author=author,
                chat_title=chat.get("title") or chat.get("username") or "",
                date=message.get("date"),
            )
        )
    return messages


class TelegramSource:
    """Опрос канала: `getUpdates` без вебхука (вебхук требует публичного адреса)."""

    name = "telegram"

    def __init__(self, token: str | None, *, api_base: str = API_BASE, fetch_json=None) -> None:
        self.token = (token or "").strip()
        self.api_base = api_base.rstrip("/")
        self._fetch_json = fetch_json or self._http_get

    # --- HTTP -----------------------------------------------------------
    def _http_get(self, url: str) -> dict:
        request = urllib.request.Request(url, headers={"User-Agent": "AI-Freelance-Copilot"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - сеть/токен/лимит: одна ошибка канала
            raise TelegramError(f"Telegram недоступен: {exc}") from exc

    def _url(self, method: str, **params) -> str:
        query = urllib.parse.urlencode({key: value for key, value in params.items() if value is not None})
        # Токен в URL — требование Bot API; в лог он не попадает (см. `safe_url`).
        return f"{self.api_base}/bot{self.token}/{method}" + (f"?{query}" if query else "")

    def safe_url(self, method: str) -> str:
        """Адрес без токена — для логов и сообщений об ошибке."""
        return f"{self.api_base}/bot<token>/{method}"

    # --- API ------------------------------------------------------------
    def poll(self, offset: int | None = None, *, limit: int = 50, timeout: int = 0) -> TelegramPoll:
        if not self.token:
            raise TelegramError(
                "не задан токен бота: TELEGRAM_BOT_TOKEN в окружении или параметр --token"
            )
        payload = self._fetch_json(self._url("getUpdates", offset=offset, limit=limit, timeout=timeout))
        if not payload.get("ok"):
            raise TelegramError(f"Telegram отказал: {payload.get('description') or payload}")
        updates = payload.get("result") or []
        messages = extract_messages(updates)
        next_offset = None
        for update in updates:
            update_id = update.get("update_id")
            if isinstance(update_id, int) and (next_offset is None or update_id >= next_offset):
                next_offset = update_id + 1
        return TelegramPoll(messages=messages, next_offset=next_offset, raw_count=len(updates))

    def to_orders(self, poll: TelegramPoll) -> list[Order]:
        return [message.to_order() for message in poll.messages]
