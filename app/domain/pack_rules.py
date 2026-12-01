"""Правила пакета, которые решаются до и вместо модели.

Зачем отдельный модуль: пакет «входящие заявки» не сравнивает обращение с профилем
исполнителя — сравнивать нечего. Зато у него есть свои проверки, и они дешёвые:

* **стоп-слова** («сделайте бесплатно») — ответ даёт человек, а не модель;
* **обязательные поля** (клиент, канал, тип) — без них карточка бесполезна;
* **нет суммы** — обращение, за которое неизвестно кто заплатит, не принимают молча;
* **повтор** — тот же клиент по той же теме внутри окна: это одно обращение, а не два.

Почему до вызова модели, а не после: обращение, которое всё равно уходит человеку, не должно
стоить денег и времени. Возврат идёт тем же путём, что и обычный анализ — запись, статус,
аудит — просто без строки расхода.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.domain.field_registry import FieldRegistry, load_registry
from app.domain.models.analysis import Recommendation
from app.domain.models.order import Order
from app.domain.pack import PackSpec

logger = logging.getLogger(__name__)

# Поля, без которых карточка не собирается, даже если пакет их не назвал.
BASE_REQUIRED = ("title",)


@dataclass(frozen=True, slots=True)
class PackVerdict:
    """Готовое решение по пакету: слово домена, общее решение и причина."""

    decision: str
    recommendation: Recommendation
    reason: str
    rule: str


def _attribute(order: Order, name: str) -> object | None:
    attributes = getattr(order, "attributes", None) or {}
    return attributes.get(name)


def _field_value(order: Order, spec) -> object | None:
    """Значение поля заявки: из колонки или из дополнительных полей пакета."""
    if spec.column:
        if spec.column == "source":
            return getattr(order, "source", None)
        if spec.column == "client_name":
            return getattr(order, "client_name", None)
        if spec.column == "budget_min":
            return getattr(order, "budget_min", None)
        return getattr(order, spec.column, None)
    return _attribute(order, spec.name)


def _registry_for(pack: PackSpec) -> FieldRegistry:
    try:
        return load_registry(pack.id)
    except Exception:  # noqa: BLE001 - реестр не обязателен для гейта
        logger.warning("реестр полей пакета %s недоступен", pack.id)
        return load_registry("freelance")


def _stop_word(text: str, words: str) -> str | None:
    haystack = (text or "").lower()
    for raw in (words or "").split(","):
        word = raw.strip().lower()
        if word and word in haystack:
            return word
    return None


_TITLE_PREFIXES = ("повторно:", "повтор:", "re:", "fw:", "fwd:", "срочно:", "ещё раз:")


def normalize_title(title: str) -> str:
    """Тема без служебных приписок: «Повторно: счёт за март» = «счёт за март».

    Без этого повтор ловился только при буквальном совпадении, а клиенты пишут
    «Re:», «Повторно:» и «Fwd:» — и каждый такой ответ становился новой заявкой.
    """
    text = (title or "").strip().lower()
    changed = True
    while changed:
        changed = False
        for prefix in _TITLE_PREFIXES:
            if text.startswith(prefix):
                text = text[len(prefix):].strip(" :—-")
                changed = True
    return " ".join(text.split())


def _has_amount(order: Order) -> bool:
    if order.budget_min or order.budget_max:
        return True
    amount = _attribute(order, "amount")
    if amount in (None, ""):
        return False
    try:
        return float(str(amount).replace(" ", "").replace("\u00a0", "")) > 0
    except ValueError:
        return False


def pack_gate(
    order: Order,
    pack: PackSpec,
    rules,
    *,
    duplicate_of: int | None = None,
) -> PackVerdict | None:
    """Решить обращение без модели. `None` — решение остаётся за моделью и правилами домена."""
    if not pack.uses_profile_matching:
        found = _stop_word(order.full_text, rules.text("stop_words"))
        if found:
            return _verdict(pack, "escalate", f"В обращении стоп-слово «{found}»", "stop_word")

        registry = _registry_for(pack)
        missing: list[str] = []
        for name in BASE_REQUIRED + pack.required_payload:
            spec = registry.field(name)
            if spec is None:
                continue
            value = _field_value(order, spec)
            if value in (None, "", []):
                missing.append(spec.label)
        if missing:
            return _verdict(
                pack,
                "escalate",
                "Не хватает полей: " + ", ".join(missing),
                "missing_fields",
            )

        if not _has_amount(order):
            word = rules.text("missing_amount_decision") or "escalate"
            return _verdict(
                pack,
                word,
                "В обращении не указана сумма — сколько заплатит клиент, неизвестно",
                "missing_amount",
            )

    if duplicate_of is not None:
        return _verdict(
            pack,
            "escalate",
            f"Повтор обращения (первое — №{duplicate_of}): решение принимает человек",
            "duplicate",
        )
    return None


def _verdict(pack: PackSpec, decision: str, reason: str, rule: str) -> PackVerdict:
    if decision not in pack.decision_map:
        logger.warning("пакет %s не знает решение %r — ухожу в «человеку»", pack.id, decision)
        decision = pack.review_decision or next(iter(pack.decision_map))
    return PackVerdict(
        decision=decision,
        recommendation=pack.decision_map[decision],
        reason=reason,
        rule=rule,
    )
