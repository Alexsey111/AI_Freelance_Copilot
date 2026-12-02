"""Пакет правил: что система делает в конкретном домене.

Зачем отдельный тип: до этого контракт ответа модели был фрилансовым. `AnalysisResult`
с `extra="forbid"` содержал поля `match_score`, `draft_reply` и просьбу «откликнуться»,
поэтому пакет чужого домена (например, «поддержка») падал бы в `LLMInvalidResponseError`
на 100 % обращений — не потому, что модель плоха, а потому, что схема не та.

Пакет описывает ровно две вещи:
  * словарь вердиктов своего домена и как они ложатся на три общих решения
    (взять / не взять / человеку);
  * какие поля модель обязана заполнить в `payload`, кроме общих.

Типовые поля (`match_score`, `draft_reply`, ...) остаются проекцией для интерфейса:
у пакета поддержки их может не быть, и это нормально — `None`, а не ошибка.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from app.domain.models.analysis import Recommendation

logger = logging.getLogger(__name__)

PACKS_DIR = Path(__file__).resolve().parent.parent.parent / "packs"


class PackError(RuntimeError):
    """Пакет не читается или противоречит себе: ошибка поставки, а не пользователя."""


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
    # Правила, которые пакет использует, и их значения по умолчанию.
    rules: tuple[str, ...] = ()
    defaults: dict[str, object] = field(default_factory=dict)
    # Шаблоны карточки и отчёта на языке заказчика.
    templates: dict[str, str] = field(default_factory=dict)
    # Подписи решений и запрещённые в этом домене слова.
    vocabulary: dict[str, object] = field(default_factory=dict)
    # Тексты для панели: подзаголовок и названия показателей. Экран читает их
    # из пакета, иначе на одном продукте написано «фриланс», а продаётся «заявки».
    panel: dict[str, object] = field(default_factory=dict)
    extra: dict[str, str] = field(default_factory=dict)

    def decisions(self) -> tuple[str, ...]:
        return tuple(self.decision_map)

    def words(self) -> dict[str, str]:
        """Подписи решений для человека: `{"accept": "принять в работу"}`."""
        return {
            str(key): str(value)
            for key, value in self.vocabulary.items()
            if key != "forbidden_words"
        }

    def decision_words(self) -> dict[str, str]:
        """Слово пакета для общего решения: `{"apply": "принять в работу"}`."""
        words = self.words()
        out: dict[str, str] = {}
        for verdict, decision in self.decision_map.items():
            if verdict in words:
                out[str(getattr(decision, "value", decision))] = words[verdict]
        return out

    def forbidden_words(self) -> tuple[str, ...]:
        raw = self.vocabulary.get("forbidden_words") or ()
        return tuple(str(item).lower() for item in raw)

    def template(self, name: str) -> str:
        return str(self.templates.get(name, ""))

    def panel_text(self, key: str, default: str = "") -> str:
        """Текст панели из пакета; нет — честное умолчание, а не пустая строка."""
        value = self.panel.get(key)
        return str(value) if value else default

    def panel_kpi_all(self) -> dict[str, str]:
        """Все подписи показателей пакета как строки: их отдаёт API и читает экран."""
        labels = self.panel.get("kpi")
        if not isinstance(labels, dict):
            return {}
        return {str(key): str(value) for key, value in labels.items()}

    def panel_kpi(self, key: str, default: str) -> str:
        labels = self.panel.get("kpi") or {}
        return str(labels.get(key) or default)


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
    vocabulary={"apply": "откликаться", "skip": "пропустить", "review": "на проверку"},
    # Подписи панели у пакета по умолчанию: экран читает их так же, как у остальных.
    panel={
        "analysis_title": "ИИ-анализ (Endpoint №3)",
        "subtitle": (
            "MVP ядра системы автоматизации фриланса: заказ → ИИ-анализ соответствия профилю → "
            "черновик отклика → ручная проверка сомнительных результатов → аудит."
        ),
        "kpi": {
            "orders": "Заказов",
            "analyses": "Анализов",
            "review": "Ждут проверки",
            "recommended": "Рекомендовано к отклику",
            "valid_json": "Доля корректных JSON",
            "review_share": "Ушло на проверку",
            "avg_time": "Среднее время анализа",
        },
    },
)

PACKS: dict[str, PackSpec] = {DEFAULT_PACK.id: DEFAULT_PACK}


def _read_file(pack_id: str) -> PackSpec | None:
    path = PACKS_DIR / pack_id / "pack.json"
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PackError(f"пакет {path} не разбирается: {exc}") from exc

    decisions_raw = raw.get("decisions") or {}
    decision_map: dict[str, Recommendation] = {}
    for word, target in decisions_raw.items():
        try:
            decision_map[str(word)] = Recommendation(str(target))
        except ValueError as exc:
            raise PackError(
                f"{path}: решение «{word}» ведёт в неизвестное «{target}» "
                f"(допустимо: {', '.join(item.value for item in Recommendation)})"
            ) from exc
    if not decision_map:
        decision_map = dict(DEFAULT_PACK.decision_map)

    review_decision = raw.get("review_decision")
    if review_decision is not None and review_decision not in decision_map:
        raise PackError(
            f"{path}: «человеку» назначено неизвестное решение «{review_decision}»"
        )

    return PackSpec(
        id=str(raw.get("id") or pack_id),
        label=str(raw.get("label") or pack_id),
        decision_map=decision_map,
        required_payload=tuple(str(item) for item in raw.get("required_payload", [])),
        review_decision=str(review_decision) if review_decision else None,
        requires_draft=bool(raw.get("requires_draft", True)),
        uses_profile_matching=bool(raw.get("uses_profile_matching", True)),
        rules=tuple(str(item) for item in raw.get("rules", [])),
        defaults=dict(raw.get("defaults") or {}),
        templates={str(key): str(value) for key, value in (raw.get("templates") or {}).items()},
        vocabulary=dict(raw.get("vocabulary") or {}),
        panel=dict(raw.get("panel") or {}),
    )


@lru_cache(maxsize=16)
def load_pack(pack_id: str = "freelance") -> PackSpec:
    """Пакет из файла; файла нет — заводской фриланс, битый файл — `PackError`."""
    key = (pack_id or DEFAULT_PACK.id).strip().lower()
    if key in PACKS:
        return PACKS[key]
    spec = _read_file(key)
    if spec is None:
        # Неизвестное имя не кэшируем под собой: иначе «пакета нет» становится отдельным
        # пакетом-двойником, и сравнение `pack_by_id("нет") is pack_by_id("freelance")`
        # перестаёт быть правдой в зависимости от порядка тестов.
        logger.warning("пакета %s нет в %s — беру заводской", key, PACKS_DIR)
        return load_pack(DEFAULT_PACK.id)
    PACKS[spec.id] = spec
    return spec


def pack_by_id(pack_id: str | None) -> PackSpec:
    """Пакет по имени; неизвестный — заводской, а не падение на живой системе."""
    return load_pack((pack_id or "").strip().lower() or DEFAULT_PACK.id)


def register_pack(spec: PackSpec) -> PackSpec:
    """Зарегистрировать пакет в памяти (тесты и конфигурация заказчика без файла)."""
    PACKS[spec.id] = spec
    return spec
