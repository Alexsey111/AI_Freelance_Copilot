"""Контракт вызова модели: ошибки, политика повтора, стоимость и журнал вызова.

Всё это — правила домена, а не детали провайдера: какая ошибка повторяется, что считается
мусором вместо ответа, почему `cost_rub` может быть `null`. Домен держит их у себя, чтобы
сервис анализа не зависел от `app.infrastructure`; адаптеры (OpenAI, mock) импортируют
отсюда и остаются заменяемыми.

Собрано из трёх бывших инфраструктурных модулей (`llm/base`, `llm/retry`, `llm/call_log`)
без изменения поведения: те же имена, те же тексты, те же форматы строк журнала.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping

from app.domain.run_context import current_run_id
from app.domain.usage import cost_rub

logger = logging.getLogger("llm.call")

PROMPT_VERSION = "v1.0"



RAW_OUTPUT_LIMIT = 20000

class LLMError(RuntimeError):
    """Базовая ошибка LLM-слоя. Любая такая ошибка -> ручная проверка (ТЗ §14.5)."""
class LLMUnavailableError(LLMError):
    """Провайдер не сконфигурирован/недоступен (нет ключа, сеть, 401/403/5xx)."""
class LLMTimeoutError(LLMError):
    """Провайдер не ответил в отведённое время (ТЗ §8, пример error="LLM timeout")."""
class LLMInvalidResponseError(LLMError):
    """Модель вернула невалидный JSON или JSON, не соответствующий схеме (ТЗ §29.3)."""

def truncate_raw(raw: str | None, limit: int = RAW_OUTPUT_LIMIT) -> str | None:
    """Ограничить размер "сырого" ответа, сохраняемого в БД."""
    if raw is None:
        return None
    return raw if len(raw) <= limit else raw[:limit] + "\n...[обрезано]"

RETRY_LATER = "retry_later"
NEEDS_HUMAN = "needs_human"
RETRYABLE_STATUSES = frozenset({408, 409, 425, 429})
RETRY_AFTER_LIMIT_S = 60.0

def error_status(exc: BaseException | None) -> int | None:
    """HTTP-статус из исключения или из его причины (SDK кладёт его по-разному)."""
    seen = 0
    current = exc
    while current is not None and seen < 4:
        status = getattr(current, "status_code", None)
        if status is None:
            response = getattr(current, "response", None)
            status = getattr(response, "status_code", None)
        if isinstance(status, int):
            return status
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
        seen += 1
    return None
def retry_after_s(exc: BaseException | None) -> float | None:
    """`Retry-After` из ответа провайдера в секундах. Нет заголовка или мусор — None."""
    if exc is None:
        return None
    headers = getattr(exc, "headers", None)
    if headers is None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None
def is_retryable(exc: BaseException | None) -> bool:
    """Стоит ли повторять этот сбой: сеть — да, 400/401/403/422 — нет."""
    if isinstance(exc, LLMInvalidResponseError):
        return False
    status = error_status(exc)
    if status is None:
        # Сеть, соединение, таймаут: статуса нет, значит провайдер не ответил — повторяем.
        return True
    return status in RETRYABLE_STATUSES or 500 <= status < 600
def classify(exc: BaseException | None) -> str:
    """Судьба заявки по ошибке: вернуть в очередь или отдать человеку."""
    if isinstance(exc, LLMInvalidResponseError):
        return NEEDS_HUMAN
    if isinstance(exc, LLMTimeoutError):
        return RETRY_LATER
    status = error_status(exc)
    if status is not None:
        return RETRY_LATER if is_retryable(exc) else NEEDS_HUMAN
    if isinstance(exc, LLMUnavailableError):
        # Без статуса: сеть, соединение, незнакомый сбой SDK — провайдер не ответил.
        return RETRY_LATER
    if isinstance(exc, LLMError):
        return NEEDS_HUMAN
    return RETRY_LATER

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
