"""Одна строка журнала на каждый вызов модели.

Пять полей, без которых разбор инцидента начинается заново: `request_id`, `model`,
`duration_ms`, `status`, `cost_rub`. Строка пишется и на успех, и на ошибку — иначе самая
дорогая часть (упавшие и повторные вызовы) в журнале не видна.

`request_id` берётся из прогона (`X-Run-Id`), если вызов идёт внутри прогона, иначе
генерируется: связать строку журнала с заявкой и прогоном должно быть можно без чтения кода.

Стоимость считается по прайсу из настроек (`llm_price_in_rub_per_1m` / `..._out`). Прайс
не задан — `cost_rub: null`, а не ноль: ноль читается как «бесплатно» и усыпляет.

В строке хранятся и **сами цены**, а не только рубли. Причина: рубли без прайса — это число,
которое нельзя ни воспроизвести, ни объяснить через месяц. У другого тарифа, другой модели
или после смены тарифов провайдера `cost_rub` будет другим при тех же токенах, и спор
«почему 1,37, а у меня 4 ₽» решается только парой «токены × прайс», записанной в момент вызова.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping

from app.domain.run_context import current_run_id
from app.domain.usage import cost_rub

logger = logging.getLogger("llm.call")


def new_request_id() -> str:
    """Идентификатор вызова, когда прогона нет: строка, а не пустое место в журнале."""
    return "req-" + uuid.uuid4().hex[:12]


def current_request_id() -> str:
    """`run-<id>` внутри прогона, иначе новый `req-...`."""
    run_id = current_run_id()
    return f"run-{run_id}" if run_id is not None else new_request_id()


def call_cost(
    usage: Mapping | None,
    settings=None,
    *,
    price_in: float | None = None,
    price_out: float | None = None,
) -> float | None:
    """Стоимость вызова по usage и прайсу; ничего не задано — None.

    Цены можно передать явно: тогда работает не конфиг, а источник правил (окно настроек).
    """
    if not usage:
        return None
    if price_in is None and price_out is None and settings is not None:
        price_in = getattr(settings, "llm_price_in_rub_per_1m", None)
        price_out = getattr(settings, "llm_price_out_rub_per_1m", None)
    return cost_rub(
        usage.get("tokens_in"),
        usage.get("tokens_out"),
        price_in_rub_per_1m=price_in,
        price_out_rub_per_1m=price_out,
    )


def call_prices(settings) -> tuple[float | None, float | None]:
    """Прайс, по которому посчитана стоимость: (₽/1М входных, ₽/1М выходных)."""
    return (
        getattr(settings, "llm_price_in_rub_per_1m", None),
        getattr(settings, "llm_price_out_rub_per_1m", None),
    )


def log_call(
    *,
    model: str | None,
    duration_ms: int,
    status: str,
    cost: float | None,
    request_id: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    attempts: int | None = None,
    price_in_rub_per_1m: float | None = None,
    price_out_rub_per_1m: float | None = None,
) -> dict:
    """Записать строку журнала и вернуть её же (для аудита и тестов)."""
    payload = {
        "request_id": request_id or current_request_id(),
        "model": model,
        "duration_ms": int(duration_ms),
        "status": status,
        "cost_rub": cost,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "attempts": attempts,
        # Прайс момента вызова: без него `cost_rub` не воспроизводится после смены тарифа.
        "price_in_rub_per_1m": price_in_rub_per_1m,
        "price_out_rub_per_1m": price_out_rub_per_1m,
    }
    logger.info("llm_call %s", json.dumps(payload, ensure_ascii=False))
    return payload
