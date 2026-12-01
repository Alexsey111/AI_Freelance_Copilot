"""Пакет правил: что система делает в конкретном домене.

Зачем отдельный тип: до этого контракт ответа модели был фрилансовым. `AnalysisResult`
с `extra="forbid"` содержал поля `match_score`, `draft_reply` и просьбу «откликнуться»,
поэтому пакет «поддержка» или «входящие заявки» падал бы в `LLMInvalidResponseError`
на 100 % заявок — не потому, что модель плоха, а потому, что схема не та.

Пакет описывает ровно две вещи:
  * словарь вердиктов своего домена и как они ложатся на три общих решения
    (взять / не взять / человеку);
  * какие поля модель обязана заполнить в `payload`, кроме общих.

Типовые поля (`match_score`, `draft_reply`, ...) остаются проекцией для интерфейса:
у пакета поддержки их может не быть, и это нормально — `None`, а не ошибка.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.domain.models.analysis import Recommendation


@dataclass(frozen=True, slots=True)
class PackSpec:
    """Описание домена: вердикты, обязательные поля, как их читать."""

    id: str
    label: str
    # Вердикт пакета -> общее решение. Ключи — то, что модель имеет право вернуть.
    decision_map: dict[str, Recommendation]
    # Какие поля payload обязательны. Пусто — модель свободна.
    required_payload: tuple[str, ...] = ()
    # Какой вердикт означает «человеку» (для проверки согласованности needs_review).
    review_decision: str | None = None
    # Из каких полей payload брать типовые значения для интерфейса.
    score_field: str = "match_score"
    draft_field: str = "draft_reply"
    matched_field: str = "matched_skills"
    missing_field: str = "missing_skills"
    # Нужен ли готовый текст ответа: у фриланса без черновика решение не принимается,
    # у поддержки вердикт «ответить» сам по себе достаточен.
    requires_draft: bool = True
    # Сравниваем ли заявку с профилем исполнителя: у поддержки профиль не при чём,
    # и правила «скор ниже порога / расхождение с расчётом» к ней неприменимы.
    uses_profile_matching: bool = True
    extra: dict[str, str] = field(default_factory=dict)

    def decisions(self) -> tuple[str, ...]:
        return tuple(self.decision_map)


DEFAULT_PACK = PackSpec(
    id="freelance",
    label="Фриланс-заказы",
    decision_map={
        "apply": Recommendation.APPLY,
        "skip": Recommendation.SKIP,
        "review": Recommendation.REVIEW,
    },
    required_payload=(),
    review_decision="review",
)

PACKS: dict[str, PackSpec] = {DEFAULT_PACK.id: DEFAULT_PACK}


def pack_by_id(pack_id: str | None) -> PackSpec:
    """Пакет по имени; неизвестный — заводской, а не падение на живой системе."""
    if not pack_id:
        return DEFAULT_PACK
    return PACKS.get(pack_id.strip().lower(), DEFAULT_PACK)


def register_pack(spec: PackSpec) -> PackSpec:
    """Зарегистрировать пакет (используется тестами и будущим `pack.json`)."""
    PACKS[spec.id] = spec
    return spec
