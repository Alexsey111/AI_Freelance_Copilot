"""Детерминированный офлайн-провайдер (ТЗ §17).

Нужен, чтобы тесты и демонстрация не зависели от API и денег. Никаких сетевых вызовов.
Поведение воспроизводит все ветки ТЗ §14: нехватка данных, низкое соответствие,
невалидный JSON, таймаут.
"""

from __future__ import annotations

import asyncio
import json

from app.domain.matching import match_order_to_profile
from app.domain.models.analysis import AnalysisResult, Recommendation
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.infrastructure.llm.base import (
    PROMPT_VERSION,
    LLMInvalidResponseError,
    LLMTimeoutError,
)

# Ключевые слова, включающие сценарии в mock-провайдере (только для тестов и демонстрации).
# Каждый триггер соответствует одному из случаев ТЗ §14, чтобы правило проверялось сквозь API,
# а не только юнит-тестом на внутреннем методе.
TRIGGER_BAD_JSON = "MOCK_BAD_JSON"  # §14.2 невалидный ответ модели
TRIGGER_TIMEOUT = "MOCK_TIMEOUT"  # §14.5 ошибка LLM
TRIGGER_LOW_MATCH = "MOCK_LOW_MATCH"  # низкая уверенность при хорошем расчёте по профилю
TRIGGER_LOW_CONFIDENCE = "MOCK_LOW_CONFIDENCE"  # модель сама просит проверку
TRIGGER_INFLATED = "MOCK_INFLATED"  # завышенная оценка: расхождение с расчётом по профилю
TRIGGER_NO_DRAFT = "MOCK_NO_DRAFT"  # apply без черновика отклика


class MockProvider:
    """MockProvider из ТЗ §17: заранее известный, детерминированный результат."""

    name = "mock"

    def __init__(
        self,
        model: str = "mock-model",
        *,
        delay_s: float = 0.0,
        min_description_chars: int = 40,
    ) -> None:
        self.model = model
        self.delay_s = delay_s
        self.min_description_chars = min_description_chars
        self.calls: list[dict] = []
        # Mock тоже отдаёт usage: прогоны и тесты должны видеть расход, пусть и условный.
        self.last_usage: dict[str, int | None] = {}
        # Одна попытка: журнал вызова не должен показывать «null» там, где повторов не было.
        self.last_attempts = 1

    def _pack(self, profile: Profile):
        """Пакет домена: mock обязан отвечать в терминах того же домена, что и живой провайдер.

        Иначе демо пакета «входящие заявки» получало фрилансерский ответ «соответствие
        профилю не определено» — карточка на языке заказчика превращалась в тыкву.
        """
        from app.domain.pack import pack_by_id

        preferences = getattr(profile, "preferences", None) or {}
        return pack_by_id(preferences.get("pack_id") or preferences.get("domain"))

    def _pack_answer(self, order: Order, pack) -> AnalysisResult:
        """Ответ для пакета без сравнения с профилем: решение по сумме и полноте данных.

        Mock не изображает ум: он проверяет то же, что проверила бы живая модель на хорошем
        промпте — указана ли сумма и есть ли о чём говорить. Это делает демо честным:
        видно, какие обращения система берёт сама, а какие отдаёт человеку.
        """
        amount = order.budget_min if order.budget_min is not None else order.budget_max
        escalate = pack.review_decision or "escalate"
        if amount is None or float(amount or 0) <= 0:
            decision = escalate
            reason = "Сумма не указана: сколько заплатит клиент, из обращения не ясно"
        elif (order.description or "").strip():
            decision = "accept" if "accept" in pack.decision_map else escalate
            reason = "Обращение понятное, сумма указана, тип определён — можно принять в работу"
        else:
            decision = escalate
            reason = "Текст обращения пустой: нечего разбирать"
        return AnalysisResult(
            match_score=None,
            recommendation=pack.decision_map[decision],
            reason=reason,
            matched_skills=[],
            missing_skills=[],
            draft_reply=None,
            needs_review=pack.decision_map[decision] is Recommendation.REVIEW,
            review_reason=reason if pack.decision_map[decision] is Recommendation.REVIEW else None,
        )

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        self.calls.append({"order_id": order.id, "profile_id": profile.id})
        prompt_chars = len(order.full_text) + 200
        self.last_usage = {
            "tokens_in": prompt_chars // 3,
            "tokens_out": 120,
            "latency_ms": int(self.delay_s * 1000),
        }
        text = order.full_text.upper()

        if TRIGGER_TIMEOUT in text:
            raise LLMTimeoutError("LLM timeout (mock)")
        if TRIGGER_BAD_JSON in text:
            raise LLMInvalidResponseError('Mock: модель вернула "не json" вместо JSON')

        missing = order.missing_data(self.min_description_chars)
        if missing:
            return AnalysisResult(
                match_score=None,
                recommendation=Recommendation.REVIEW,
                reason="Недостаточно данных для надёжной оценки",
                matched_skills=[],
                missing_skills=[],
                draft_reply=None,
                needs_review=True,
                review_reason="; ".join(missing),
            )

        pack = self._pack(profile)
        if not pack.uses_profile_matching:
            return self._pack_answer(order, pack)

        outcome = match_order_to_profile(_order_skills(order), profile.normalized_skills)
        score = outcome.score
        if TRIGGER_LOW_MATCH in text and score is not None:
            score = min(score, 0.1)
        if score is None:
            return AnalysisResult(
                match_score=None,
                recommendation=Recommendation.REVIEW,
                reason=outcome.reason or "Не удалось определить соответствие профилю",
                matched_skills=outcome.matched_skills,
                missing_skills=outcome.missing_skills,
                draft_reply=None,
                needs_review=True,
                review_reason="Не удалось определить соответствие профилю исполнителя",
            )

        if TRIGGER_LOW_CONFIDENCE in text:
            score = 0.5
            return AnalysisResult(
                match_score=score,
                recommendation=Recommendation.REVIEW,
                reason="Mock: модель не уверена в оценке соответствия",
                matched_skills=outcome.matched_skills,
                missing_skills=outcome.missing_skills,
                draft_reply=None,
                needs_review=True,
                review_reason="Низкая уверенность модели --- требуется проверка человеком",
            )

        # §14.4: модель рекомендует отклик, но черновик не сформирован --- бизнес-логика
        # обязана понизить решение до ручной проверки.
        if TRIGGER_NO_DRAFT in text:
            return AnalysisResult(
                match_score=score,
                recommendation=Recommendation.APPLY,
                reason="Mock: заказ подходит профилю",
                matched_skills=outcome.matched_skills,
                missing_skills=outcome.missing_skills,
                draft_reply=None,
                needs_review=False,
                review_reason=None,
            )

        # §14.3/§14.6: модель завышает оценку относительно расчёта по профилю.
        if TRIGGER_INFLATED in text:
            return AnalysisResult(
                match_score=0.99,
                recommendation=Recommendation.APPLY,
                reason="Mock: заказ отлично подходит профилю",
                matched_skills=outcome.matched_skills,
                missing_skills=outcome.missing_skills,
                draft_reply=_draft_reply(order, profile, outcome.matched_skills or ["Python"]),
                needs_review=False,
                review_reason=None,
            )

        recommendation = Recommendation.APPLY if score >= 0.5 else Recommendation.SKIP
        draft = None
        if recommendation is Recommendation.APPLY:
            draft = _draft_reply(order, profile, outcome.matched_skills)
        return AnalysisResult(
            match_score=score,
            recommendation=recommendation,
            reason=outcome.reason,
            matched_skills=outcome.matched_skills,
            missing_skills=outcome.missing_skills,
            draft_reply=draft,
            needs_review=False,
            review_reason=None,
        )

    # Вспомогательное: mock умеет отдавать свой "сырой" ответ так же, как реальный провайдер.
    def raw_of(self, result: AnalysisResult) -> str:
        return json.dumps(result.model_dump(mode="json"), ensure_ascii=False)

    @property
    def prompt_version(self) -> str:
        return PROMPT_VERSION


def _order_skills(order: Order) -> list[str]:
    from app.domain.matching import extract_skills

    return extract_skills(order.full_text)


def _draft_reply(order: Order, profile: Profile, matched: list[str]) -> str:
    skills = ", ".join(matched) if matched else "Python"
    return (
        f"Здравствуйте!\n\n"
        f"Меня заинтересовал ваш заказ «{order.title}». "
        f"По профилю у меня есть опыт в: {skills}. "
        f"{profile.summary}\n\n"
        f"По вашей задаче могу предложить следующий план: уточнить требования, "
        f"собрать прототип ключевой части, показать результат и затем довести до "
        f"полной реализации с тестами и документацией.\n\n"
        f"Готов начать в ближайшее время и держать вас в курсе на каждом этапе. "
        f"Подскажите, пожалуйста, удобный формат связи и есть ли уже наработки по проекту?\n\n"
        f"С уважением,\n{profile.name}"
    )
