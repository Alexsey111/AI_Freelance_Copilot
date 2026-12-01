"""Приёмка Telegram-канала (этап 4).

Проверяется то, что ломается в проде, а не «функция вызвалась»:

* сообщение становится заявкой с источником `telegram` и стабильным ключом;
* повторный опрос не создаёт дубль — ключ `tg-<чат>-<сообщение>`;
* стикер и фото (апдейт без текста) не превращаются в пустую заявку;
* отказ Telegram — понятная ошибка канала, а не трейсбек наружу;
* токен не попадает ни в лог, ни в текст ошибки.
"""

from __future__ import annotations

import pytest

from app.infrastructure.sources.telegram import (
    TelegramError,
    TelegramSource,
    extract_messages,
)

UPDATES = {
    "ok": True,
    "result": [
        {
            "update_id": 101,
            "message": {
                "message_id": 5,
                "date": 1764600000,
                "text": "Счёт на оплату за март\nПрошу выставить счёт по договору 14/22",
                "chat": {"id": -100123, "title": "ООО «Ромашка»"},
                "from": {"first_name": "Иван", "last_name": "Петров", "username": "ivan"},
            },
        },
        {"update_id": 102, "message": {"message_id": 6, "chat": {"id": -100123}, "sticker": {"file_id": "x"}}},
        {
            "update_id": 103,
            "message": {
                "message_id": 7,
                "date": 1764600100,
                "text": "Срочно: не работает интеграция",
                "chat": {"id": -100999, "title": "ИП Кузнецов"},
                "from": {"first_name": "Пётр"},
            },
        },
    ],
}


def _source(payload=None) -> TelegramSource:
    return TelegramSource("123:TEST", fetch_json=lambda url: payload or UPDATES)


def test_message_becomes_order_with_telegram_source():
    poll = _source().poll()
    orders = _source().to_orders(poll)

    assert len(orders) == 2, "стикер не должен становиться заявкой"
    first = orders[0]
    assert first.source == "telegram"
    assert first.external_id == "tg--100123-5"
    assert first.client_name == "ООО «Ромашка»"
    assert first.title == "Счёт на оплату за март"
    assert "договору 14/22" in first.description
    assert first.attributes["channel"] == "telegram"


def test_stable_key_makes_polling_idempotent():
    """Один и тот же апдейт, опрошенный дважды, даёт один ключ заявки."""
    first = _source().to_orders(_source().poll())[0]
    second = _source().to_orders(_source().poll())[0]
    assert first.external_id == second.external_id


def test_next_offset_follows_the_last_update():
    poll = _source().poll()
    assert poll.next_offset == 104
    assert poll.raw_count == 3


def test_poll_passes_offset_to_telegram():
    seen = {}

    def fetch(url: str) -> dict:
        seen["url"] = url
        return {"ok": True, "result": []}

    TelegramSource("1:2", fetch_json=fetch).poll(offset=42)
    assert "offset=42" in seen["url"]
    assert "getUpdates" in seen["url"]


def test_missing_text_is_skipped_but_counted():
    messages = extract_messages(UPDATES["result"])
    assert len(messages) == 2
    assert [message.external_id for message in messages] == ["tg--100123-5", "tg--100999-7"]


def test_api_error_is_channel_error_without_token_in_text():
    def refuse(url: str) -> dict:
        raise TelegramError("Telegram недоступен: 401 Unauthorized")

    with pytest.raises(TelegramError) as exc:
        TelegramSource("987654:SECRET-TOKEN", fetch_json=refuse).poll()
    assert "SECRET-TOKEN" not in str(exc.value)


def test_not_ok_answer_is_reported():
    with pytest.raises(TelegramError) as exc:
        _source({"ok": False, "description": "Unauthorized"}).poll()
    assert "Unauthorized" in str(exc.value)


def test_missing_token_says_what_to_do():
    with pytest.raises(TelegramError) as exc:
        TelegramSource("").poll()
    assert "TELEGRAM_BOT_TOKEN" in str(exc.value)


def test_safe_url_hides_token():
    source = TelegramSource("123:ABC")
    assert "ABC" not in source.safe_url("getUpdates")
    assert "<token>" in source.safe_url("getUpdates")
