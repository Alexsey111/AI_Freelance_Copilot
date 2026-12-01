"""Результат анализа (ТЗ §7, §12) --- строгая Pydantic-схема.

Принципиальный момент проекта: LLM не возвращает произвольный текст, она возвращает
строго структурированный результат, который валидируется до сохранения в БД.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Recommendation(str, Enum):
    APPLY = "apply"
    SKIP = "skip"
    REVIEW = "review"


class ReviewStatus(str, Enum):
    """Решение человека по записи, попавшей в ручную проверку (ТЗ §25)."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class AnalysisResult(BaseModel):
    """Строгая схема ответа ИИ (ТЗ §12)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    match_score: float | None = Field(default=None, ge=0.0, le=1.0)
    recommendation: Recommendation
    reason: str
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    draft_reply: str | None = None
    needs_review: bool
    review_reason: str | None = None
    # Данные пакета, не ставшие типовыми полями. Хранятся как есть, чтобы новый домен
    # не требовал новой колонки и новой миграции.
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_review_consistency(self) -> AnalysisResult:
        """ТЗ §12: needs_review=true -> review_reason обязателен;
        needs_review=false -> review_reason = null.
        """
        if self.needs_review and not (self.review_reason or "").strip():
            raise ValueError("needs_review=true требует непустой review_reason")
        if not self.needs_review and self.review_reason is not None:
            raise ValueError("needs_review=false требует review_reason=null")
        return self

    @model_validator(mode="after")
    def _check_review_is_safe(self) -> AnalysisResult:
        """ТЗ §13/§29: результат, ушедший на ручную проверку, безопасен ---
        без выдуманного скора и без готового к отправке текста.
        """
        if self.needs_review:
            if self.draft_reply is not None:
                raise ValueError("needs_review=true требует draft_reply=null")
            if self.recommendation is not Recommendation.REVIEW:
                raise ValueError("needs_review=true требует recommendation=review")
        if not self.needs_review and self.recommendation is Recommendation.REVIEW:
            raise ValueError("recommendation=review требует needs_review=true")
        return self

    @classmethod
    def from_envelope(cls, envelope: DecisionEnvelope, pack) -> AnalysisResult:
        """Спроецировать конверт пакета в типовой результат для интерфейса.

        Ошибки здесь — не «модель плохая», а «пакет и модель не договорились»: неизвестный
        вердикт или отсутствующее обязательное поле. Их поднимает разбор ответа и переводит
        в `LLMInvalidResponseError`, то есть заявка уходит человеку, а не роняет прогон.
        """
        decision = (envelope.decision or "").strip().lower()
        if decision not in pack.decision_map:
            raise ValueError(
                f"пакет «{pack.label}» не знает вердикт «{decision}»; "
                f"допустимо: {', '.join(pack.decisions())}"
            )
        for name in pack.required_payload:
            if envelope.payload.get(name) in (None, "", [], {}):
                raise ValueError(f"пакет «{pack.label}» требует поле «{name}» в payload")

        recommendation = pack.decision_map[decision]
        payload = dict(envelope.payload)
        needs_review = bool(envelope.needs_review) or recommendation is Recommendation.REVIEW
        if pack.review_decision and decision == pack.review_decision:
            needs_review = True

        # Скор соответствия берётся только из поля пакета. Уверенность модели — её
        # самооценка, а не совпадение с профилем: подставлять её значит выдавать
        # «модель уверена» за «заявка подходит».
        score = payload.get(pack.score_field)
        try:
            score_value = float(score) if score is not None else None
        except (TypeError, ValueError):
            score_value = None
        if score_value is not None and not 0.0 <= score_value <= 1.0:
            score_value = None

        def _skills(name: str) -> list[str]:
            raw = payload.get(name) or []
            if not isinstance(raw, (list, tuple)):
                return []
            return [str(item) for item in raw][:50]

        draft = payload.get(pack.draft_field)
        review_reason = (payload.get("review_reason") or envelope.reason) if needs_review else None
        return cls(
            match_score=score_value,
            recommendation=recommendation,
            reason=envelope.reason,
            matched_skills=_skills(pack.matched_field),
            missing_skills=_skills(pack.missing_field),
            draft_reply=None if needs_review else draft,
            needs_review=needs_review,
            review_reason=review_reason,
            payload=payload,
        )

    @classmethod
    def review_fallback(cls, review_reason: str, reason: str) -> AnalysisResult:
        """Безопасный результат для случаев §14.2/§14.3/§14.5 (невалидный JSON, ошибка LLM,
        не удалось определить соответствие). Ничего не выдумывает.
        """
        return cls(
            match_score=None,
            recommendation=Recommendation.REVIEW,
            reason=reason,
            matched_skills=[],
            missing_skills=[],
            draft_reply=None,
            needs_review=True,
            review_reason=review_reason,
        )


class DecisionEnvelope(BaseModel):
    """Конверт ответа модели: одинаковый для любого пакета.

    Модель отвечает не фрилансовым набором полей, а «что решил + почему + данные».
    Всё, что относится к домену, лежит в `payload` и проверяется пакетом, а не этим
    классом. Благодаря этому новый пакет не требует правки контракта.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: str
    reason: str
    needs_review: bool = False
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    payload: dict[str, Any] = Field(default_factory=dict)


@dataclass(slots=True)
class Analysis:
    """Сохранённый результат анализа (строка таблицы analyses)."""

    id: int | None = None
    order_id: int | None = None
    profile_id: int | None = None
    match_score: float | None = None
    recommendation: str = Recommendation.REVIEW.value
    reason: str = ""
    matched_skills: list[str] = None  # type: ignore[assignment]
    missing_skills: list[str] = None  # type: ignore[assignment]
    draft_reply: str | None = None
    needs_review: bool = False
    review_reason: str | None = None
    review_status: str | None = None
    review_comment: str | None = None
    reviewed_at: datetime | None = None
    raw_output: str | None = None
    model: str | None = None
    prompt_version: str | None = None
    error: str | None = None
    # Данные пакета, не ставшие колонками (миграция 0015).
    payload: dict | None = None
    # Расход вызова модели: NULL — неизвестно, а не «бесплатно».
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_rub: float | None = None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.matched_skills is None:
            self.matched_skills = []
        if self.missing_skills is None:
            self.missing_skills = []
