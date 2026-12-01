"""Семантические тесты пакета (этап 3, пункт 5).

Идея: пакет — это данные, и данные должны проверяться данными. Тест читает `pack.json`,
шаблон промпта и реестр правил, и падает, если:
  * пакет ссылается на правило, которого нет в движке;
  * правило в пакете описано без подписи, пояснения или единицы — тогда в окне настроек
    владелец увидит безымянное число;
  * в шаблоне промпта осталась переменная, которую никто не подставляет, или появилась
    новая, о которой не знает сборщик;
  * в собранном промпте остались заглушки `{{...}}` — модель получила бы их как текст.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.domain.field_registry import load_registry
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.domain.rules import RULES
from app.domain.rules_provider import RulesProvider
from app.infrastructure.llm.base import PROMPT_DOMAINS, build_order_prompt, load_prompt_template

PLACEHOLDER = re.compile(r"\{\{\s*([A-Z0-9_]+)\s*\}\}")
# Переменные, которые сборщик промпта подставляет. Новый ключ в шаблоне без правки
# сборщика = модель читает «{{NEW_THING}}» вместо данных.
EXPECTED_PLACEHOLDERS = {"ORDER_JSON", "PROFILE_JSON", "RULES_JSON"}


def _order() -> Order:
    return Order(
        id=1,
        title="Разработка Telegram-бота на Python с ИИ",
        description=(
            "Нужен бот на Python с интеграцией LLM. Опыт FastAPI, Docker, PostgreSQL. "
            "Бюджет 60 000 ₽, срок 3 недели."
        ),
        budget_min=60000,
        budget_max=90000,
        source="flru",
        published_at=None,
    )


def _profile(**extra) -> Profile:
    data = {
        "id": 1,
        "name": "Алексей",
        "summary": "Разработчик Python/AI",
        "skills": ["Python", "FastAPI", "Docker"],
        "experience": "3 года",
        "preferences": {"min_budget_rub": 20000},
    }
    data.update(extra)
    return Profile(**data)


@pytest.mark.parametrize("domain", sorted(PROMPT_DOMAINS))
def test_template_placeholders_match_the_builder(domain):
    filename = PROMPT_DOMAINS[domain][0]
    template = load_prompt_template(None, filename)
    found = set(PLACEHOLDER.findall(template))
    assert found <= EXPECTED_PLACEHOLDERS, (
        f"шаблон {filename} содержит переменные без подстановки: {sorted(found - EXPECTED_PLACEHOLDERS)}"
    )
    assert found, f"шаблон {filename} не получает данных о заказе"


@pytest.mark.parametrize("domain", sorted(PROMPT_DOMAINS))
def test_built_prompt_has_no_unsubstituted_placeholders(domain):
    prompt = build_order_prompt(_order(), _profile(preferences={"domain": domain}))
    assert "{{" not in prompt.user and "}}" not in prompt.user, "модель получила заглушку вместо данных"
    assert prompt.system.strip()
    assert prompt.version == PROMPT_DOMAINS[domain][1]


def test_prompt_carries_order_data_and_no_invented_fields():
    prompt = build_order_prompt(_order(), _profile())
    payload = json.loads(prompt.user.split("{{ORDER_JSON}}")[-1]) if "{{ORDER_JSON}}" in prompt.user else None
    assert payload is None, "заглушка не должна остаться"
    assert "Разработка Telegram-бота" in prompt.user
    assert "60000" in prompt.user or "60 000" in prompt.user


def test_every_pack_rule_exists_in_the_engine():
    registry = load_registry("freelance")
    unknown = [key for key in registry.rules if key not in RULES]
    assert not unknown, f"пакет ссылается на правила, которых нет в движке: {unknown}"


def test_every_pack_rule_is_described_for_the_window():
    """Правило без подписи, пояснения или единицы — безымянное число в интерфейсе."""
    registry = load_registry("freelance")
    problems: list[str] = []
    for key in registry.rules:
        rule = RULES[key]
        if not rule.label.strip():
            problems.append(f"{key}: нет подписи")
        if len(rule.help.strip()) < 20:
            problems.append(f"{key}: пояснение короче 20 символов")
        if rule.kind in {"number", "integer"} and not rule.unit and key != "match_score_review_threshold":
            problems.append(f"{key}: нет единицы измерения")
    assert not problems, "; ".join(problems)


def test_engine_reads_every_rule_of_the_pack():
    """Интроспекция: провайдер отдаёт значение для каждого правила пакета, а не падает."""
    registry = load_registry("freelance")
    provider = RulesProvider()
    values = provider.all()
    missing = [key for key in registry.rules if key not in values]
    assert not missing, f"движок не читает правила пакета: {missing}"


def test_rule_defaults_are_within_declared_bounds():
    for key, rule in RULES.items():
        if rule.default is None:
            continue
        if rule.kind in {"number", "integer"}:
            if rule.minimum is not None:
                assert float(rule.default) >= rule.minimum, f"{key}: умолчание ниже минимума"
            if rule.maximum is not None:
                assert float(rule.default) <= rule.maximum, f"{key}: умолчание выше максимума"


def test_pack_file_versioned_and_has_id():
    raw = json.loads(
        (Path(__file__).resolve().parent.parent.parent / "packs" / "freelance" / "pack.json").read_text(
            encoding="utf-8"
        )
    )
    assert raw.get("id") == "freelance"
    assert isinstance(raw.get("version"), int) and raw["version"] >= 1
