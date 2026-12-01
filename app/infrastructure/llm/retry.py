"""Совместимый фасад: политика повтора живёт в домене.

Повтор — это решение по классу ошибки, а не «ещё раз на всякий случай»; такое правило
принадлежит домену и лежит в `app.domain.llm_contract`. Модуль оставлен для старых
импортов адаптеров и тестов.
"""

import random
from dataclasses import dataclass

from app.domain.llm_contract import (  # noqa: F401
    NEEDS_HUMAN,
    RETRY_AFTER_LIMIT_S,
    RETRY_LATER,
    RETRYABLE_STATUSES,
    classify,
    error_status,
    is_retryable,
)

# Имя `retry_after_s` реэкспортируется отдельным алиасом: внутри `RetryPolicy.delay_s`
# так называется параметр, и ruff справедливо ругается на переопределение.
from app.domain.llm_contract import retry_after_s as retry_after_seconds  # noqa: E402

retry_after_s = retry_after_seconds  # noqa: F401  (совместимость старых импортов)


@dataclass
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
