"""Сумма из текста письма: единственное число, которое канал достаёт сам.

Зачем: в почте сумма почти всегда есть — «сумма 48000», «48 000 ₽», «стоимость работ —
12 500 руб». Без этого любое письмо уходило человеку с причиной «сумма не указана»,
и канал выглядел сломанным, хотя данные в письме были.

Правила, чтобы не выдумывать:
* берём только число с денежным признаком (`₽`, `руб`, `руб.`, `р.`) или со словом
  «сумма/стоимость/бюджет/оплата» перед ним;
* «тыс»/«тысяч» умножает на 1000, «млн» — на миллион;
* номер договора, ИНН, телефон и даты не подходят: у них нет денежного признака;
* не нашли — `None`, и решение принимает правило «нет суммы» (человеку), а не догадка.
"""

from __future__ import annotations

import re

MONEY_HINT = re.compile(
    r"(?:сумм[аыуе]|стоимост[ьи]|бюджет[ае]?|оплат[аыуе]|к\s+оплате|итого)\W{0,12}"
    r"(\d[\d\s\u00a0.,]*)\s*(тыс(?:яч[аи]?)?\.?|млн\.?|₽|руб\.?|р\.)?",
    re.IGNORECASE,
)
AMOUNT_WITH_CURRENCY = re.compile(
    r"(\d[\d\s\u00a0.,]*)\s*(тыс(?:яч[аи]?)?\.?|млн\.?)?\s*(₽|руб\.?|р\.)\b",
    re.IGNORECASE,
)


def _to_number(raw: str, multiplier: str | None) -> float | None:
    text = (raw or "").strip().replace("\u00a0", "").replace(" ", "")
    # «48.000» в русской записи — это 48 тысяч, а «48.5» — дробь.
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif text.count(",") == 1 and len(text.split(",")[-1]) in (1, 2):
        text = text.replace(",", ".")
    elif text.count(".") == 1 and len(text.split(".")[-1]) == 3:
        text = text.replace(".", "")
    else:
        text = text.replace(",", "").replace(".", "")
    try:
        value = float(text)
    except ValueError:
        return None
    factor = 1.0
    if multiplier:
        lowered = multiplier.lower()
        if lowered.startswith("тыс"):
            factor = 1000.0
        elif lowered.startswith("млн"):
            factor = 1_000_000.0
    value *= factor
    # Меньше ста рублей — это не сумма обращения, а «оплата 50 р.» за что-то мелкое.
    return value if value >= 100 else None


def extract_amount(text: str) -> float | None:
    """Сумма из письма/сообщения; `None`, если денежный признак не найден."""
    if not text:
        return None
    # Сначала «<число> ₽/руб»: самый надёжный признак, даже без слова «сумма».
    for match in AMOUNT_WITH_CURRENCY.finditer(text):
        value = _to_number(match.group(1), match.group(2))
        if value:
            return value
    for match in MONEY_HINT.finditer(text):
        value = _to_number(match.group(1), match.group(2))
        if value:
            return value
    return None
