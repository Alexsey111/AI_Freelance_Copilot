"""Карточка решения на языке заказчика.

Зачем не просто «взять JSON и показать»: продаётся не JSON. Продаётся фраза, которую
руководитель может прочитать вслух: что за обращение, от кого, на какую сумму, что система
решила и почему. Поэтому текст карточки — часть пакета (`templates.card`), а подписи решений —
`vocabulary`, и оба лежат в `pack.json`, а не в коде.

Отдельная проверка: карточка пакета «входящие заявки» не должна содержать фрилансерских слов
(«отклик», «ставка ₽/час»). Это не косметика: на демо такая фраза выдаёт, что продукт сделан
для другой отрасли, и разговор заканчивается.
"""

from __future__ import annotations

from app.domain.models.order import Order
from app.domain.pack import PackSpec


def _money(value: object) -> str:
    if value in (None, ""):
        return "не указана"
    try:
        number = float(str(value).replace(" ", "").replace("\u00a0", ""))
    except (TypeError, ValueError):
        return str(value)
    text = f"{number:,.0f}".replace(",", " ")
    return f"{text} ₽"


def _attribute(order: Order, name: str) -> object | None:
    return (getattr(order, "attributes", None) or {}).get(name)


def render_card(order: Order, analysis, pack: PackSpec, *, sla_hours: int | None = None) -> str:
    """Собрать карточку по шаблону пакета; неизвестный шаблон — короткая сводка."""
    template = pack.template("card")
    decision_value = getattr(analysis, "recommendation", None)
    decision = getattr(decision_value, "value", decision_value) or ""
    words = pack.words()
    # Общее решение -> слово домена: человек должен видеть «принять в работу», а не «apply».
    label = ""
    for word, target in pack.decision_map.items():
        if getattr(target, "value", target) == decision:
            label = words.get(word) or word
            break
    reason = getattr(analysis, "review_reason", None) or getattr(analysis, "reason", "") or "—"

    values = {
        "id": getattr(order, "id", "") or "",
        "title": getattr(order, "title", "") or "",
        "client": getattr(order, "client_name", None) or _attribute(order, "client") or "не указан",
        "channel": getattr(order, "source", "") or _attribute(order, "channel") or "не указан",
        "request_type": _attribute(order, "request_type") or "не определён",
        "urgency": _attribute(order, "urgency") or "обычная",
        "amount": _money(
            getattr(order, "budget_min", None)
            if getattr(order, "budget_min", None) is not None
            else _attribute(order, "amount")
        ),
        "sla_hours": sla_hours if sla_hours is not None else "—",
        "decision": label or decision or "—",
        "reason": reason,
        "description": (getattr(order, "description", "") or "")[:400],
    }
    if not template:
        return (
            f"Заявка №{values['id']} · {values['title']}\n"
            f"Решение: {values['decision']}\nПричина: {values['reason']}"
        )
    try:
        return template.format(**values)
    except KeyError:
        # Шаблон заказчика может ссылаться на поле, которого нет: не роняем разбор,
        # отдаём то, что собралось, и пишем причину в лог.
        import logging

        logging.getLogger(__name__).warning("в шаблоне карточки неизвестное поле: %r", template)
        safe = {key: values.get(key, "") for key in ("id", "title", "decision", "reason")}
        return f"Заявка №{safe['id']} · {safe['title']}\nРешение: {safe['decision']}\nПричина: {safe['reason']}"


def forbidden_hits(text: str, pack: PackSpec) -> list[str]:
    """Какие запрещённые слова пакета попали в текст (для демо-проверки)."""
    haystack = (text or "").lower()
    return [word for word in pack.forbidden_words() if word in haystack]
