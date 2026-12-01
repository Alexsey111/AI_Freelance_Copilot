"""Unit: вызов модели без сети — таймаут, 429/Retry-After, 400 и мусор вместо JSON.

Четыре сценария урока 3, каждый — критерий приёмки:
  1. таймаут → `retry_later`, ровно 2 повтора, суммарное время не больше 3× таймаута;
  2. 429 → пауза из `Retry-After` и повтор, а не мгновенный второй запрос;
  3. 400 → человеку, без повторов (повтор не исправит payload);
  4. невалидный JSON → один повтор с текстом ошибки, потом человеку.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.infrastructure.llm.base import (
    LLMInvalidResponseError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from app.infrastructure.llm.openai_adapter import OpenAIProvider
from app.infrastructure.llm.retry import NEEDS_HUMAN, RETRY_LATER, RetryPolicy, classify

ORDER = Order(
    id=21,
    title="Автоматизация разбора заявок",
    description="Нужен разбор входящих заявок по правилам, уведомление в почту, отчёт за неделю.",
    budget_min=60000,
    budget_max=90000,
)
PROFILE = Profile(id=1, name="Профиль", skills=["Python", "n8n"], summary="Автоматизация")

VALID_RAW = (
    '{"match_score": 0.7, "recommendation": "apply", "reason": "подходит", '
    '"matched_skills": ["Python"], "missing_skills": [], '
    '"draft_reply": "Здравствуйте! Готов обсудить.", '
    '"needs_review": false, "review_reason": null}'
)


class _StatusError(Exception):
    def __init__(self, status: int, headers: dict | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status
        if headers:
            self.headers = headers


class _Completions:
    """Ответы по сценарию: список «что вернуть на попытке N» (исключение или текст)."""

    def __init__(self, script: list[object]) -> None:
        self.script = script
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        step = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, float):
            await asyncio.sleep(step)
            step = VALID_RAW
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50)
        message = SimpleNamespace(content=step)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


def _provider(completions: _Completions, **kwargs) -> OpenAIProvider:
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return OpenAIProvider(
        model="test-model",
        api_key=None,
        client=client,
        rules={"min_description_chars": 40},
        **kwargs,
    )


@pytest.fixture
def sleeps(monkeypatch):
    """Заменяет паузы записью: проверяем величину паузы, а не ждём её."""
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return recorded


async def test_timeout_retries_twice_then_retry_later(sleeps):
    completions = _Completions([LLMTimeoutError("медленно")])
    provider = _provider(
        completions,
        timeout_s=0.01,
        retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=0.05, jitter=0.0),
    )
    with pytest.raises(LLMTimeoutError):
        await provider.analyze_order(ORDER, PROFILE)

    assert len(completions.calls) == 3  # первый вызов + ровно 2 повтора
    assert provider.last_attempts == 3
    # Суммарное время ожидания не превышает трёх таймаутов: паузы короткие и растут.
    assert sum(sleeps) <= 3 * 0.01 + 0.05 + 0.1 + 1e-9
    assert classify(LLMTimeoutError("медленно")) == RETRY_LATER


async def test_429_waits_for_retry_after_and_retries(sleeps):
    completions = _Completions([_StatusError(429, {"retry-after": "0.2"}), VALID_RAW])
    provider = _provider(
        completions,
        retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=0.0, jitter=0.0),
    )
    result = await provider.analyze_order(ORDER, PROFILE)

    assert result.match_score == 0.7
    assert len(completions.calls) == 2
    assert sleeps and sleeps[0] >= 0.2  # пауза провайдера, а не мгновенный второй запрос


async def test_400_goes_to_human_without_retries(sleeps):
    completions = _Completions([_StatusError(400)])
    provider = _provider(
        completions,
        retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=0.0, jitter=0.0),
    )
    with pytest.raises(LLMUnavailableError) as caught:
        await provider.analyze_order(ORDER, PROFILE)

    assert len(completions.calls) == 1
    assert sleeps == []
    assert classify(caught.value) == NEEDS_HUMAN


async def test_invalid_json_retries_once_with_feedback_then_human(sleeps):
    completions = _Completions(["извините, не могу"])  # всегда мусор
    provider = _provider(
        completions,
        retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=0.0, jitter=0.0),
    )
    with pytest.raises(LLMInvalidResponseError):
        await provider.analyze_order(ORDER, PROFILE)

    assert len(completions.calls) == 2  # один повтор, а не три попытки
    retry_user = completions.calls[1]["messages"][1]["content"]
    assert "не прошёл проверку схемы" in retry_user
    assert classify(LLMInvalidResponseError("не JSON")) == NEEDS_HUMAN


async def test_invalid_then_valid_succeeds_on_second_attempt(sleeps):
    completions = _Completions(["{не json}", VALID_RAW])
    provider = _provider(
        completions,
        retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=0.0, jitter=0.0),
    )
    result = await provider.analyze_order(ORDER, PROFILE)

    assert result.match_score == 0.7
    assert provider.last_attempts == 2
    # Токены суммируются по попыткам: оплачены оба вызова, а не только удачный.
    assert provider.last_usage["tokens_in"] == 200
    assert provider.last_usage["tokens_out"] == 100


async def test_empty_answer_is_retried_once_not_three_times(sleeps):
    completions = _Completions(["   "])
    provider = _provider(
        completions,
        retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=0.0, jitter=0.0),
    )
    with pytest.raises(LLMInvalidResponseError):
        await provider.analyze_order(ORDER, PROFILE)
    assert len(completions.calls) == 2
