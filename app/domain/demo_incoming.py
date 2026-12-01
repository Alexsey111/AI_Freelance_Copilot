"""Демо-прогон пакета «входящие заявки» на 20 обращениях.

Зачем: демо — это не слайд, а работающая система на данных заказчика. Здесь берутся
`packs/incoming-requests/demo/requests.json`, кладутся в базу, разбираются тем же сервисом,
что и на живом контуре, и складываются в карточки на языке заказчика.

Проверяется три вещи, каждая из которых ломает продажу:
  * каждое обращение получило решение (не «упало», не «зависло»);
  * карточка не содержит фрилансерских слов — пакет и шаблон действительно другие;
  * решения распределены осмысленно: не «всё принять» и не «всё человеку».

Запуск из терминала: `python -m app.cli demo-incoming --db data/demo-incoming.db`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from app.domain.card import forbidden_hits, render_card
from app.domain.models.order import Order
from app.domain.pack import PACKS_DIR, pack_by_id

DEMO_PACK = "incoming-requests"
DEMO_FILE = PACKS_DIR / DEMO_PACK / "demo" / "requests.json"


@dataclass(slots=True)
class DemoResult:
    order_id: int
    title: str
    decision: str
    reason: str
    card: str


def load_demo_requests(path: Path | None = None) -> list[dict]:
    file = path or DEMO_FILE
    return json.loads(file.read_text(encoding="utf-8"))


async def run_demo(service, orders, *, path: Path | None = None) -> list[DemoResult]:
    """Прогнать демо-набор через сервис анализа с уже настроенным пакетом."""
    return await run_requests(service, orders, load_demo_requests(path), pack_id=DEMO_PACK)


async def run_requests(
    service, orders, requests: list[dict], *, pack_id: str = DEMO_PACK
) -> list[DemoResult]:
    """Прогнать СПИСОК обращений через сервис анализа.

    Вынесено из `run_demo`, потому что тем же путём идёт проверка писем заказчика
    (`app/domain/sample_check.py`): демо и проверка обязаны считать одинаково, иначе
    обещание «на ваших письмах будет так же» перестаёт быть правдой.

    `orders` — репозиторий заявок, `service` — `AnalysisService`.
    Пакет включается через профиль: `preferences.pack_id`.
    """
    profile = service.profiles.get_active()
    if profile is None:
        raise RuntimeError("нет активного профиля: демо некуда приложить")
    if (profile.preferences or {}).get("pack_id") != pack_id:
        preferences = {**(profile.preferences or {}), "pack_id": pack_id}
        updated = service.profiles.update_profile(profile.id, {"preferences": preferences})
        profile = updated or profile
        profile.preferences = preferences
        service.rules.invalidate()

    pack = pack_by_id(pack_id)
    results: list[DemoResult] = []
    for item in requests:
        order = Order(
            title=item["title"],
            description=item.get("description", ""),
            client_name=item.get("client"),
            source=item.get("channel") or "email",
            external_id=item.get("external_id"),
            budget_min=item.get("amount"),
            currency="RUB",
            attributes={
                "client": item.get("client") or "",
                "channel": item.get("channel") or "email",
                "request_type": item.get("request_type") or "письмо",
                "urgency": item.get("urgency") or "обычная",
            },
        )
        created = orders.add(order)
        outcome = await service.analyze_order(created.id, profile.id)
        card = render_card(
            outcome.order,
            outcome.result,
            pack,
            sla_hours=service.rules.integer("sla_response_hours"),
        )
        results.append(
            DemoResult(
                order_id=created.id,
                title=created.title,
                decision=outcome.result.recommendation.value,
                reason=outcome.result.review_reason or outcome.result.reason or "",
                card=card,
            )
        )
    return results


def summary(results: list[DemoResult], pack_id: str = DEMO_PACK) -> dict:
    """Сводка для отчёта: сколько решений каждого типа и есть ли чужие слова."""
    pack = pack_by_id(pack_id)
    counts: dict[str, int] = {}
    hits: list[str] = []
    for item in results:
        counts[item.decision] = counts.get(item.decision, 0) + 1
        hits.extend(forbidden_hits(item.card, pack))
    return {"total": len(results), "by_decision": counts, "forbidden_words": sorted(set(hits))}


def render_report(results: list[DemoResult], pack_id: str = DEMO_PACK) -> str:
    pack = pack_by_id(pack_id)
    data = summary(results, pack_id)
    words = pack.words()
    accepted = sum(count for key, count in data["by_decision"].items() if key == "apply")
    declined = sum(count for key, count in data["by_decision"].items() if key == "skip")
    escalated = sum(count for key, count in data["by_decision"].items() if key == "review")
    template = pack.template("report")
    values = {
        "accepted": accepted,
        "declined": declined,
        "escalated": escalated,
        "avg_hours": "—",
        "cost": "—",
        "accepted_word": words.get("accept", "принято"),
    }
    head = template.format(**values) if template else "Входящие заявки"
    lines = [head, "", "Карточки:"]
    for item in results:
        lines.extend(["", item.card])
    return "\n".join(lines)
