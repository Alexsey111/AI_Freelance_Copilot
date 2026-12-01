"""Unit: политика повторов — что повторяем, сколько ждём, чем заканчиваем.

Это ответы на вопросы урока 3, проверяемые без сети:
  * повторять ли 400 (нет) и 429 (да, с паузой из `Retry-After`);
  * чем заканчивается таймаут и мусор вместо ответа для заявки.
"""

from __future__ import annotations

import pytest

from app.infrastructure.llm.base import (
    LLMError,
    LLMInvalidResponseError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from app.infrastructure.llm.retry import (
    NEEDS_HUMAN,
    RETRY_LATER,
    RetryPolicy,
    classify,
    retry_after_s,
)


class _HttpError(Exception):
    def __init__(self, status: int, headers: dict | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status
        if headers:
            self.headers = headers


def test_backoff_grows_and_has_ceiling():
    policy = RetryPolicy(base_backoff_s=0.5, max_backoff_s=4.0, jitter=0.0)
    assert [policy.delay_s(n) for n in (1, 2, 3, 4, 5)] == [0.5, 1.0, 2.0, 4.0, 4.0]


def test_retry_after_beats_own_backoff_but_not_forever():
    policy = RetryPolicy(base_backoff_s=0.5, jitter=0.0)
    # Провайдер просит 2 с — ждём его паузу, а не свои 0,5.
    assert policy.delay_s(1, retry_after_s=2.0) == 2.0
    # Просит час — ждём минуту и возвращаем заявку в очередь, а не держим воркер.
    assert policy.delay_s(1, retry_after_s=3600) == 60.0


def test_retry_after_is_read_from_response_headers_too():
    """У SDK статус и заголовки лежат на response, у httpx — на самом исключении."""
    nested = Exception("boom")
    nested.response = type("R", (), {"headers": {"Retry-After": "3"}})()
    assert retry_after_s(nested) == 3.0
    assert retry_after_s(_HttpError(429, {"retry-after": "1.5"})) == 1.5
    assert retry_after_s(_HttpError(429, {"retry-after": "скоро"})) is None
    assert retry_after_s(_HttpError(429)) is None


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_client_side_errors_go_to_human_not_to_queue(status):
    error = _HttpError(status)
    assert classify(error) == NEEDS_HUMAN


@pytest.mark.parametrize("status", [408, 409, 425, 429, 500, 502, 503, 504])
def test_provider_blinks_go_back_to_queue(status):
    assert classify(_HttpError(status)) == RETRY_LATER


def test_network_and_timeout_are_retryable():
    assert classify(ConnectionResetError("connection reset")) == RETRY_LATER
    assert classify(LLMTimeoutError("LLM timeout")) == RETRY_LATER
    assert classify(LLMUnavailableError("Провайдер LLM недоступен")) == RETRY_LATER


def test_model_garbage_is_human_not_retry():
    """Повтор по мусору уже был внутри провайдера: наружу — «человеку», не «в очередь»."""
    assert classify(LLMInvalidResponseError("не JSON")) == NEEDS_HUMAN
    assert classify(LLMError("что-то ещё")) == NEEDS_HUMAN


def test_invalid_retry_budget_is_separate_from_attempts():
    policy = RetryPolicy(max_attempts=3, invalid_retries=1)
    assert policy.allows_invalid_retry(1) is True
    assert policy.allows_invalid_retry(2) is False
