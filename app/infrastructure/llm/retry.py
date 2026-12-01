"""Политика вызова модели: что повторять, сколько ждать, чем закончить.

Правило, которое здесь зашито: повтор — это решение по классу ошибки, а не «ещё раз на всякий
случай». Повторяем то, что провайдер мог моргнуть (сеть, 408/409/425/429, 5xx), и не повторяем
то, что не изменится от второй попытки (400, 401, 403, 422) — там повтор только тратит время
и деньги.

Второй класс, которого нет у обычного retry-декоратора: **мусор вместо ответа**. Модель ответила,
но JSON не прошёл схему — это не сбой провайдера, и бесконечно повторять нельзя: одна попытка
с текстом ошибки, дальше человек. Поэтому бюджет повторов по мусору отдельный
(`invalid_retries = 1`), а не «третья попытка из общих».

Классификация наружу (`classify`) — то, чем сервис решает судьбу заявки:
`retry_later` (вернуть в очередь) или `needs_human` (человеку, повтор бессмысленен).
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from app.infrastructure.llm.base import (
    LLMError,
    LLMInvalidResponseError,
    LLMTimeoutError,
    LLMUnavailableError,
)

RETRY_LATER = "retry_later"
NEEDS_HUMAN = "needs_human"

# Статусы, на которых имеет смысл повторить: моргнул провайдер, а не наш payload.
RETRYABLE_STATUSES = frozenset({408, 409, 425, 429})
# Дольше минуты ждать лимит бессмысленно: заявка должна вернуться в очередь, а не висеть.
RETRY_AFTER_LIMIT_S = 60.0


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Сколько попыток, сколько ждать между ними и сколько раз повторять мусор."""

    max_attempts: int = 3
    base_backoff_s: float = 0.5
    max_backoff_s: float = 8.0
    jitter: float = 0.2
    invalid_retries: int = 1

    def delay_s(self, attempt: int, retry_after_s: float | None = None) -> float:
        """Пауза перед следующей попыткой после `attempt`.

        Экспонента (0,5 → 1 → 2 с) с потолком и джиттером ±20 %, чтобы двадцать клиентов
        не ударили по провайдеру одновременно. Если провайдер сам сказал `Retry-After`,
        его пауза главнее нашей, но не дольше минуты.
        """
        delay = min(self.base_backoff_s * (2 ** (max(1, attempt) - 1)), self.max_backoff_s)
        if retry_after_s is not None:
            delay = min(max(delay, retry_after_s), RETRY_AFTER_LIMIT_S)
        if self.jitter:
            delay *= 1 + random.uniform(-self.jitter, self.jitter)
        return max(0.0, delay)

    def allows_invalid_retry(self, invalid_used: int) -> bool:
        """Остался ли бюджет повтора на «модель ответила мусором»."""
        return invalid_used <= self.invalid_retries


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
