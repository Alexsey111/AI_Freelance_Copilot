"""OpenAI-совместимый провайдер (ТЗ §16).

Специально сделан OpenAI-СОВМЕСТИМЫМ (параметр base_url), чтобы без правки бизнес-логики
работать с любым шлюзом: OpenAI, proxyapi.ru, DeepSeek, локальная ollama (/v1).
Ключ читается только из окружения/.env и никогда не логируется.
"""

from __future__ import annotations

import asyncio
import time

from app.domain.models.analysis import AnalysisResult
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.infrastructure.llm.base import (
    PROMPT_VERSION,
    LLMError,
    LLMTimeoutError,
    LLMUnavailableError,
    build_order_prompt,
    parse_analysis_result,
    truncate_raw,
)


class OpenAIProvider:
    """Провайдер поверх openai.AsyncOpenAI (chat.completions)."""

    name = "openai"

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None,
        base_url: str | None = None,
        timeout_s: float = 60.0,
        temperature: float = 0.0,
        max_output_tokens: int = 1500,
        max_attempts: int = 3,
        retry_backoff_s: float = 0.5,
        client=None,
        rules: dict | None = None,
    ) -> None:
        if client is None and not api_key:
            raise LLMUnavailableError(
                "Не задан LLM_API_KEY: укажите ключ в .env или используйте LLM_PROVIDER=mock"
            )
        self.model = model
        self.base_url = base_url
        self.timeout_s = timeout_s
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        # Повторы наши, а не SDK: max_retries=0 в клиенте ниже. Один 429 или таймаут
        # не должен валить всю пачку — на живом прогоне это стоило денег и строк в отчёте.
        self.max_attempts = max(1, int(max_attempts))
        self.retry_backoff_s = retry_backoff_s
        self.last_attempts = 0
        self.rules = rules or {}
        self.prompt_version = PROMPT_VERSION
        self.last_raw_output: str | None = None
        # Что вернул провайдер в последнем вызове. Пусто, если usage не отдан (бывает).
        self.last_usage: dict[str, int | None] = {}
        if client is not None:
            self._client = client
        else:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(
                api_key=api_key, base_url=base_url, timeout=timeout_s, max_retries=0
            )

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        prompt = build_order_prompt(order, profile, rules=self.rules)
        # Версия промпта зависит от домена профиля (фриланс/заявки) — в audit и health
        # должна попадать фактически использованная, а не константа модуля.
        self.prompt_version = prompt.version
        started = time.perf_counter()
        response = await self._call_with_retries(prompt)
        latency_ms = int((time.perf_counter() - started) * 1000)
        usage = getattr(response, "usage", None)
        self.last_usage = {
            "tokens_in": getattr(usage, "prompt_tokens", None) if usage else None,
            "tokens_out": getattr(usage, "completion_tokens", None) if usage else None,
            "latency_ms": latency_ms,
        }

        raw = (response.choices[0].message.content or "") if response.choices else ""
        self.last_raw_output = truncate_raw(raw)
        if not raw.strip():
            raise LLMError("Провайдер вернул пустой ответ")
        return parse_analysis_result(raw)

    async def _call_with_retries(self, prompt):
        """3 попытки с бэкоффом на 429/5xx/таймаут/сеть; прочие ошибки — сразу наверх.

        401/403 и невалидный запрос повторять бессмысленно: это не «провайдер моргнул»,
        а ключ или наш payload, и повтор только тратит время и деньги.
        """
        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            self.last_attempts = attempt
            try:
                return await asyncio.wait_for(
                    self._client.chat.completions.create(
                        model=self.model,
                        messages=[
                            {"role": "system", "content": prompt.system},
                            {"role": "user", "content": prompt.user},
                        ],
                        temperature=self.temperature,
                        max_tokens=self.max_output_tokens,
                        response_format={"type": "json_object"},
                    ),
                    timeout=self.timeout_s,
                )
            except TimeoutError as exc:
                last_error = LLMTimeoutError(f"LLM timeout после {self.timeout_s:g} c")
                last_error.__cause__ = exc
            except Exception as exc:  # сеть/401/429/5xx и т.п.
                last_error = LLMUnavailableError(
                    f"Провайдер LLM недоступен: {type(exc).__name__}: {exc}"
                )
                last_error.__cause__ = exc
                if not _is_retryable(exc):
                    raise last_error from exc
            if attempt < self.max_attempts:
                await asyncio.sleep(self.retry_backoff_s * (2 ** (attempt - 1)))
        assert last_error is not None
        raise last_error


def _is_retryable(exc: BaseException) -> bool:
    """Моргнул ли провайдер, или это наша ошибка."""
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status in {408, 409, 425, 429} or 500 <= status < 600
    return True  # сеть/соединение: другого статуса нет, повторяем
