"""Промпты и разбор ответа модели (инфраструктурный слой).

Ошибки вызова, политика повтора и стоимость живут в домене (`app.domain.llm_contract`)
и импортируются сюда: сервис анализа не должен зависеть от инфраструктуры, а адаптер
провайдера — должен. Имена реэкспортированы, чтобы адаптеры и тесты не меняли импорты.

Контракт провайдера принципиальный: он возвращает либо валидный `AnalysisResult`, либо
поднимает `LLMError`. Произвольный текст наружу не выходит — невалидный JSON становится
ошибкой и уходит в ручную проверку (ТЗ §29.3).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import ValidationError

from app.config import PROMPTS_DIR
from app.domain.intake import intake_facts
from app.domain.llm_contract import (  # noqa: F401  (реэкспорт для адаптеров)
    PROMPT_VERSION,
    RAW_OUTPUT_LIMIT,
    LLMError,
    LLMInvalidResponseError,
    LLMTimeoutError,
    LLMUnavailableError,
    truncate_raw,
)
from app.domain.models.analysis import AnalysisResult, DecisionEnvelope
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.domain.privacy import mask_order_payload

PROMPT_FILE = "order_analysis.txt"

PROMPT_DOMAINS: dict[str, tuple[str, str, str]] = {
    "freelance": (
        PROMPT_FILE,
        PROMPT_VERSION,
        "Ты --- модуль анализа фриланс-заказов в системе AI Freelance Copilot. "
        "Ты отвечаешь единственным JSON-объектом по заданной схеме, без пояснений и markdown.",
    ),
    "intake": (
        "request_triage.txt",
        "v1.0-intake",
        "Ты --- модуль разбора входящих заявок в системе приёма заявок. "
        "Ты отвечаешь единственным JSON-объектом по заданной схеме, без пояснений и markdown.",
    ),
}


def prompt_for_domain(domain: str | None) -> tuple[str, str, str]:
    """Вернуть (файл, версия, системная строка) для домена профиля.

    Неизвестный или пустой домен не ломает прогон: используется фриланс-промпт,
    потому что это поведение по умолчанию для профиля без настроек.
    """
    key = (domain or "freelance").strip().lower()
    return PROMPT_DOMAINS.get(key, PROMPT_DOMAINS["freelance"])

@runtime_checkable
class LLMProvider(Protocol):
    """Интерфейс провайдера (ТЗ §16)."""

    name: str
    model: str

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        """Проанализировать заказ относительно профиля исполнителя."""
        ...


@dataclass
class OrderAnalysisPrompt:
    """Готовый промпт: системная часть + пользовательская часть + версия."""

    system: str
    user: str
    version: str = PROMPT_VERSION

def load_prompt_template(
    prompts_dir: Path | None = None, filename: str = PROMPT_FILE
) -> str:
    """Прочитать шаблон промпта из prompts/<filename> (по умолчанию — фриланс)."""
    directory = prompts_dir or PROMPTS_DIR
    path = directory / filename
    if not path.exists():  # pragma: no cover - защита от битой поставки
        raise LLMError(f"Не найден файл промпта: {path}")
    return path.read_text(encoding="utf-8")

def build_order_prompt(
    order: Order,
    profile: Profile,
    *,
    rules: dict | None = None,
    prompts_dir: Path | None = None,
) -> OrderAnalysisPrompt:
    """Собрать промпт: шаблон + факты о заказе и профиле (без додумывания данных).

    Файл шаблона и системная строка выбираются доменом профиля: у компании
    (`preferences.domain = "intake"`) вместо «отклика» заявка идёт «в работу»,
    но схема ответа та же, поэтому правила и БД не меняются.
    """
    domain = (getattr(profile, "preferences", None) or {}).get("domain")
    filename, version, system = prompt_for_domain(domain)
    template = load_prompt_template(prompts_dir, filename)
    prompt_rules: dict = dict(rules or {})
    if str(domain or "").strip().lower() == "intake":
        # Числа, которые модель читает нестабильно, считает система и отдаёт фактами.
        prompt_rules["intake_facts"] = intake_facts(order, profile)
    facts = {
        # Заказ уходит внешнему провайдеру, поэтому в промпт попадает только обезличенная
        # версия (app/domain/privacy.py). Маска ставится здесь, а не в адаптере, чтобы ни один
        # провайдер не мог её обойти. missing_data считается по исходному тексту.
        "order": mask_order_payload(
            {
                "id": order.id,
                "title": order.title,
                "description": order.description,
                "budget_min": order.budget_min,
                "budget_max": order.budget_max,
                "currency": order.currency,
                "client_name": order.client_name,
                "url": order.url,
                "source": order.source,
                "missing_data": order.missing_data(
                    (rules or {}).get("min_description_chars", 40),
                    require_budget=bool(
                        (getattr(profile, "preferences", None) or {}).get(
                            "require_budget", True
                        )
                    ),
                ),
            }
        ),
        "profile": {
            "id": profile.id,
            "name": profile.name,
            "summary": profile.summary,
            "skills": profile.normalized_skills,
            "experience": profile.experience,
            "preferences": profile.preferences,
        },
    }
    user = (
        template.replace("{{ORDER_JSON}}", json.dumps(facts["order"], ensure_ascii=False, indent=2))
        .replace("{{PROFILE_JSON}}", json.dumps(facts["profile"], ensure_ascii=False, indent=2))
        .replace(
            "{{RULES_JSON}}",
            json.dumps(prompt_rules, ensure_ascii=False, indent=2),
        )
    )
    return OrderAnalysisPrompt(system=system, user=user, version=version)

def extract_json_object(raw: str) -> dict:
    """Достать JSON-объект из ответа модели.

    Модель может обернуть JSON в ```json ... ``` или добавить текст вокруг ---
    это допустимо, а вот отсутствие объекта --- уже ошибка.
    """
    if raw is None or not raw.strip():
        raise LLMInvalidResponseError("Модель вернула пустой ответ")
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise LLMInvalidResponseError(
                "В ответе модели не найден JSON-объект"
            ) from None
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMInvalidResponseError(f"Невалидный JSON от модели: {exc}") from exc
    if not isinstance(payload, dict):
        raise LLMInvalidResponseError("Модель вернула JSON не-объект")
    return payload

def parse_analysis_result(raw: str, pack=None, domain: str | None = None) -> AnalysisResult:
    """Превратить сырой ответ модели в строгий AnalysisResult (ТЗ §12).

    Поддерживаются обе формы:
      * конверт пакета — `{"decision", "reason", "needs_review", "payload"}`: так работает
        любой домен, поля домена лежат в `payload` и проверяются пакетом;
      * прежняя плоская схема — `{"match_score", "recommendation", ...}`: старые промпты и
        сохранённые ответы продолжают разбираться, иначе обновление ломает живые прогоны.
    """
    payload = extract_json_object(raw)
    if "decision" in payload and "payload" in payload:
        from app.domain.pack import DEFAULT_PACK, pack_by_id

        spec = pack or pack_by_id(domain or DEFAULT_PACK.id)
        try:
            envelope = DecisionEnvelope.model_validate(payload)
        except ValidationError as exc:
            raise LLMInvalidResponseError(
                f"Конверт ответа модели не соответствует схеме: {exc.error_count()} ошибок"
            ) from exc
        try:
            return AnalysisResult.from_envelope(envelope, spec)
        except ValueError as exc:
            raise LLMInvalidResponseError(str(exc)) from exc
    try:
        return AnalysisResult.model_validate(payload)
    except ValidationError as exc:
        raise LLMInvalidResponseError(
            f"Ответ модели не соответствует схеме AnalysisResult: {exc.error_count()} ошибок"
        ) from exc
