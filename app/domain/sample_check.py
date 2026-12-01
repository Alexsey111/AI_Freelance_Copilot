"""Проверка на письмах заказчика: обещание «пришлите примеры — покажем» должно выполняться.

В продажном разговоре звучит предложение: пришлите 15–20 своих обращений, получите карточки
решений рядом с тем, как их разобрал менеджер. Этот модуль делает такую проверку повторяемой:

* принимает письма как файлы `.eml` (выгрузка из почтового клиента) или как один JSON/JSONL
  со полями `title`, `description`, `amount`;
* гоняет их **тем же** сервисом и тем же пакетом, что и боевой контур (`run_requests`) —
  иначе проверка на письмах клиента и работа системы расходятся, и это выяснится на пилоте;
* собирает отчёт: тема, сумма (и откуда она взялась), решение, причина — чтобы клиент видел
  не «ИИ поработал», а конкретные совпадения и конкретные «отдал человеку, потому что нет суммы».

Сумма берётся из текста письма (`extract_amount`): в выгрузке из почты отдельного поля с суммой
нет, а без неё любое письмо уходит человеку — проверка выглядела бы сломанной.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from app.domain.amounts import extract_amount
from app.domain.demo_incoming import run_requests
from app.domain.pack import pack_by_id

DECISION_LABELS = {
    "apply": "принять в работу",
    "skip": "отказать",
    "review": "отдать человеку",
    "accept": "принять в работу",
    "decline": "отказать",
    "escalate": "отдать человеку",
}


class SampleCheckError(ValueError):
    """Входные данные непригодны: пустая папка, битый JSON."""


@dataclass(slots=True)
class CheckedLetter:
    title: str
    amount: float | None
    decision: str
    reason: str
    card: str


def load_letters(path: Path) -> list[dict]:
    """Письма клиента -> список обращений.

    Поддерживаются три формы, потому что у клиентов они разные: папка `.eml`, файл `.eml`,
    один JSON-массив или JSONL.
    """
    path = Path(path)
    if path.is_dir():
        files = sorted(path.glob("*.eml"))
        if not files:
            files = sorted(path.glob("*.txt"))
        if not files:
            raise SampleCheckError(f"в папке {path} нет файлов .eml")
        from app.domain.email_parser import parse_message

        letters: list[dict] = []
        for file in files:
            message = parse_message(file.read_bytes())
            letters.append(
                {
                    "title": message.subject or file.stem,
                    "description": message.body,
                    "amount": extract_amount(message.body),
                    "client": message.sender,
                    "external_id": f"check-{file.stem}",
                    "channel": "email",
                    # Письмо — это письмо: тип обращения известен из канала, как и в живом
                    # приёме (`email.to_order`). Без этого гейт «не хватает полей» отправлял
                    # человеку все письма подряд, и проверка выглядела сломанной.
                    "request_type": "письмо",
                    "urgency": "обычная",
                }
            )
        return letters

    if not path.exists():
        raise SampleCheckError(f"файл не найден: {path}")

    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
    elif path.suffix == ".json":
        items = json.loads(text)
        if isinstance(items, dict):
            items = items.get("letters") or items.get("requests") or []
    else:
        raise SampleCheckError(f"неизвестный формат: {path.suffix}. Нужен каталог .eml, .json или .jsonl")
    if not items:
        raise SampleCheckError("во входных данных нет ни одного письма")
    if not isinstance(items, list):
        raise SampleCheckError("ожидался список писем")

    letters = []
    for index, item in enumerate(items, start=1):
        body = str(item.get("description") or item.get("body") or item.get("text") or "")
        letters.append(
            {
                "title": str(item.get("title") or item.get("subject") or f"Письмо {index}")[:120],
                "description": body,
                "amount": item.get("amount") if item.get("amount") is not None else extract_amount(body),
                "client": item.get("client"),
                "external_id": str(item.get("external_id") or f"check-{index}"),
                "channel": str(item.get("channel") or "email"),
                "request_type": str(item.get("request_type") or "письмо"),
                "urgency": str(item.get("urgency") or "обычная"),
            }
        )
    return letters


async def run_check(
    service, orders, letters: list[dict], *, pack_id: str = "incoming-requests"
) -> list[CheckedLetter]:
    results = await run_requests(service, orders, letters, pack_id=pack_id)
    checked: list[CheckedLetter] = []
    for letter, result in zip(letters, results, strict=False):
        checked.append(
            CheckedLetter(
                title=result.title,
                amount=letter.get("amount"),
                decision=result.decision,
                reason=result.reason,
                card=result.card,
            )
        )
    return checked


def _money(value: float | None) -> str:
    if value is None:
        return "не указана"
    return f"{int(value):,} ₽".replace(",", " ")


def render_check(checked: list[CheckedLetter], *, pack_id: str = "incoming-requests") -> str:
    """Отчёт для клиента: сначала итог, потом построчно «письмо → решение → почему»."""
    pack = pack_by_id(pack_id)
    words = pack.words()
    accepted = sum(1 for item in checked if item.decision in {"apply", "accept"})
    declined = sum(1 for item in checked if item.decision in {"skip", "decline"})
    escalated = len(checked) - accepted - declined
    lines = [
        f"Проверка на письмах заказчика · пакет «{pack.label}»",
        "",
        f"Писем: {len(checked)}",
        f"Разобрано автоматически: {accepted} ({words.get('accept', 'принять')})",
        f"Отказано автоматически: {declined}",
        f"Отдано человеку: {escalated}",
        "",
        "Письмо | Сумма | Решение | Причина",
        "---|---|---|---",
    ]
    for item in checked:
        label = DECISION_LABELS.get(item.decision, item.decision)
        reason = (item.reason or "—").replace("|", "/")[:160]
        lines.append(f"{item.title[:60]} | {_money(item.amount)} | {label} | {reason}")
    lines.extend(
        [
            "",
            "Как читать: «отдано человеку» — это не ошибка, а защита. Система не решает вслепую:",
            "если в письме нет суммы, есть стоп-слово или не хватает данных, она зовёт человека",
            "и называет причину. Такие письма не отправляются в модель — за них не платят.",
        ]
    )
    return "\n".join(lines)
