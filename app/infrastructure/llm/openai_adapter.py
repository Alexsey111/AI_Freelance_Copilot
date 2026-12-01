"""OpenAI-совместимый провайдер (ТЗ §16).

Специально сделан OpenAI-СОВМЕСТИМЫМ (параметр base_url), чтобы без правки бизнес-логики
работать с любым шлюзом: OpenAI, proxyapi.ru, DeepSeek, локальная ollama (/v1).
Ключ читается только из окружения/.env и никогда не логируется.

Повторы свои, а не SDK: политика живёт в `retry.py`. Бюджетов ошибок два, и они разные:
  * провайдер моргнул (сеть, таймаут, 429/5xx) — до `max_attempts` попыток с бэкоффом
    и с паузой из `Retry-After`, если провайдер её прислал;
  * модель ответила мусором (не JSON / не по схеме) — ровно один повтор, и в следующий
    запрос уходит текст ошибки проверки. Дальше человек: третья попытка «на удачу» — это
    оплаченные токены без нового шанса.
"""

from __future__ import annotations

import asyncio
import time

from app.domain.models.analysis import AnalysisResult
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.domain.pack import pack_by_id
from app.infrastructure.llm.base import (
    PROMPT_VERSION,
    LLMInvalidResponseError,
    LLMTimeoutError,
    LLMUnavailableError,
    build_order_prompt,
    parse_analysis_result,
    truncate_raw,
)
from app.infrastructure.llm.retry import (
    RetryPolicy,
    is_retryable,
    retry_after_s,
)

# Что дописывается к запросу на повторе после мусорного ответа. Без текста ошибки модель
# повторяет ту же ошибку: она не знает, чем именно не прошёл прошлый ответ.
INVALID_FEEDBACK = (
    "\n\n=== ПРОВЕРКА ПРЕДЫДУЩЕГО ОТВЕТА ===\n"
    "Предыдущий ответ не прошёл проверку схемы: {error}.\n"
    "Верни один JSON-объект по схеме из задания, без markdown, пояснений и текста вокруг."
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
        invalid_retries: int = 1,
        retry_policy: RetryPolicy | None = None,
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
        self.policy = retry_policy or RetryPolicy(
            max_attempts=max(1, int(max_attempts)),
            base_backoff_s=retry_backoff_s,
            invalid_retries=max(0, int(invalid_retries)),
        )
        self.last_attempts = 0
        self.rules = rules or {}
        self.prompt_version = PROMPT_VERSION
        self.last_raw_output: str | None = None
        # Что вернул провайдер в последнем вызове. Пусто, если usage не отдан (бывает).
        # Токены суммируются по всем попыткам: повтор — это тоже оплаченные токены.
        self.last_usage: dict[str, int | None] = {}
        self._tokens_in = 0
        self._tokens_out = 0
        self._usage_seen = False
        self._pack = pack_by_id(None)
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
        # Пакет берётся из профиля: домен определяет и промпт, и контракт ответа.
        # Без этого пакет поддержки получал бы разбор по фрилансовой схеме.
        preferences = getattr(profile, "preferences", None) or {}
        self._pack = pack_by_id(str(preferences.get("pack_id") or preferences.get("domain") or ""))
        started = time.perf_counter()
        self.last_attempts = 0
        self.last_raw_output = None
        self._tokens_in = 0
        self._tokens_out = 0
        self._usage_seen = False
        try:
            return await self._complete(prompt)
        finally:
            # Латентность и расход нужны и когда вызов упал: цена упавшей попытки — тоже цена.
            self.last_usage = {
                "tokens_in": self._tokens_in if self._usage_seen else None,
                "tokens_out": self._tokens_out if self._usage_seen else None,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "attempts": self.last_attempts,
            }

    async def _complete(self, prompt) -> AnalysisResult:
        """Вызов с двумя бюджетами ошибок: сбой провайдера и мусор вместо ответа."""
        feedback = ""
        invalid_used = 0
        while True:
            self.last_attempts += 1
            try:
                response = await self._request(prompt, feedback)
            except Exception as exc:  # сеть/таймаут/401/429/5xx и т.п.
                error = self._as_llm_error(exc)
                if not is_retryable(exc) or self.last_attempts >= self.policy.max_attempts:
                    if error is exc:
                        raise
                    raise error from exc
                await self._pause(exc)
                continue

            self._remember_usage(response)
            raw = (response.choices[0].message.content or "") if response.choices else ""
            self.last_raw_output = truncate_raw(raw)
            try:
                if not raw.strip():
                    raise LLMInvalidResponseError("Модель вернула пустой ответ")
                return parse_analysis_result(raw, pack=self._pack)
            except LLMInvalidResponseError as exc:
                invalid_used += 1
                if (
                    not self.policy.allows_invalid_retry(invalid_used)
                    or self.last_attempts >= self.policy.max_attempts
                ):
                    raise
                feedback = INVALID_FEEDBACK.format(error=exc)
                await self._pause(None)

    async def _request(self, prompt, feedback: str = ""):
        """Один вызов провайдера с жёстким таймаутом на всё ожидание."""
        return await asyncio.wait_for(
            self._client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": prompt.system},
                    {"role": "user", "content": prompt.user + feedback},
                ],
                temperature=self.temperature,
                max_tokens=self.max_output_tokens,
                response_format={"type": "json_object"},
            ),
            timeout=self.timeout_s,
        )

    async def _pause(self, exc: BaseException | None) -> None:
        """Пауза перед следующей попыткой: бэкофф, а для 429 — ещё и `Retry-After`."""
        await asyncio.sleep(
            self.policy.delay_s(self.last_attempts, retry_after_s(exc) if exc else None)
        )

    @staticmethod
    def _as_llm_error(exc: BaseException) -> Exception:
        """Наш класс ошибки поверх исключения SDK: сервис различает таймаут и прочее."""
        if isinstance(exc, LLMInvalidResponseError | LLMTimeoutError | LLMUnavailableError):
            return exc
        if isinstance(exc, TimeoutError):
            return LLMTimeoutError("LLM timeout: провайдер не ответил вовремя")
        error = LLMUnavailableError(f"Провайдер LLM недоступен: {type(exc).__name__}: {exc}")
        error.__cause__ = exc
        return error

    def _remember_usage(self, response) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        tokens_in = getattr(usage, "prompt_tokens", None)
        tokens_out = getattr(usage, "completion_tokens", None)
        if tokens_in is not None:
            self._tokens_in += int(tokens_in)
            self._usage_seen = True
        if tokens_out is not None:
            self._tokens_out += int(tokens_out)
            self._usage_seen = True
