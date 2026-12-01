"""Приёмка шва «правила из окна» (этап 3, пункт 1).

Главное утверждение: значение, поставленное владельцем в окне настроек, меняет ВЕРДИКТ,
а не только подпись на экране. До шва анализ читал `app.config`, а окно писало в базу —
и 3000 ₽/ч в интерфейсе означали 1500 ₽/ч в решении.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.rules import RULES
from app.domain.rules_provider import RulesError, RulesProvider
from app.main import create_app
from tests.auth_helpers import login


def _settings(db_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        llm_provider="mock",
        min_description_chars=40,
    )


def _payload(**extra) -> dict:
    data = {
        "title": "Разработка Telegram-бота на Python с ИИ",
        "description": (
            "Нужен Telegram-бот на Python с интеграцией LLM. Требуется опыт FastAPI, "
            "REST API, Docker, работа с PostgreSQL. Бюджет фиксированный, срок 3 недели. "
            "Опишите, пожалуйста, похожие проекты и предложите план работ."
        ),
        "budget_min": 30000,
        "budget_max": 50000,
        "source": "flru",
        "external_id": "rules-001",
    }
    data.update(extra)
    return data


def _analyze_new(client: TestClient, external_id: str) -> dict:
    order_id = client.post("/api/v1/orders", json=_payload(external_id=external_id)).json()["id"]
    assert client.post(f"/api/v1/orders/{order_id}/analyze", json={}).status_code == 200
    return client.get(f"/api/v1/orders/{order_id}/analysis").json()


def test_changing_rule_in_window_changes_the_verdict(tmp_path):
    app = create_app(_settings(tmp_path / "window.db"))
    with TestClient(app) as client:
        login(client)
        before = _analyze_new(client, "window-1")
        assert before["needs_review"] is False, "исходный заказ должен решаться без человека"

        # Владелец ставит в окне требование к черновику, которое ни один отклик не выполнит.
        assert client.put(
            "/api/v1/settings/min_draft_reply_chars", json={"value": "5000"}
        ).status_code == 200

        after = _analyze_new(client, "window-2")

    assert after["needs_review"] is True
    assert "черновик" in (after["review_reason"] or "").lower()
    assert after["draft_reply"] is None, "результат на проверку не содержит готового текста"


def test_price_from_window_is_used_in_cost(tmp_path):
    app = create_app(_settings(tmp_path / "price.db"))
    with TestClient(app) as client:
        login(client)
        assert client.put(
            "/api/v1/settings/llm_price_in_rub_per_1m", json={"value": "100"}
        ).status_code == 200
        assert client.put(
            "/api/v1/settings/llm_price_out_rub_per_1m", json={"value": "300"}
        ).status_code == 200
        analysis = _analyze_new(client, "price-1")
        metrics = client.get("/api/v1/metrics").json()

    expected = (analysis["tokens_in"] * 100 + analysis["tokens_out"] * 300) / 1_000_000
    assert analysis["cost_rub"] == pytest.approx(expected, rel=1e-9)
    assert metrics["spent_today_rub"] == pytest.approx(analysis["cost_rub"], rel=1e-9)


def test_provider_priority_database_beats_settings(tmp_path):
    """База (окно) главнее установки: иначе поменять правило на живой системе нельзя."""
    from app.infrastructure.database.database import Database
    from app.infrastructure.database.repositories.settings_repository import SettingsRepository

    db_path = tmp_path / "priority.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_all()
    session = database.new_session()
    try:
        SettingsRepository(session).set("min_rate_rub_per_hour", "3000", changed_by="test")
        session.commit()
        provider = RulesProvider(repository=SettingsRepository(session), settings=None)
        assert provider.number("min_rate_rub_per_hour") == 3000.0
        provider.invalidate()
    finally:
        session.close()
        database.dispose()


def test_unknown_key_is_an_error_not_silent_none():
    with pytest.raises(RulesError):
        RulesProvider().get("нет_такого_правила")


def test_shortlist_aging_thresholds_come_from_window(tmp_path):
    """Возраст заказа считается по правилам окна, а не по константам в коде подборки."""
    from datetime import UTC, datetime, timedelta

    app = create_app(_settings(tmp_path / "shortlist.db"))
    published = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    with TestClient(app) as client:
        login(client)
        client.post(
            "/api/v1/orders",
            json=_payload(
                external_id="age-1", published_at=published, budget_min=80000, budget_max=90000
            ),
        )
        before = client.get("/api/v1/orders/shortlist").json()["items"][0]
        assert before["verdict"] == "take", before["reasons"]

        for key, value in (
            ("aging_fresh_hours", "1"),
            ("aging_stale_hours", "2"),
            ("aging_dead_hours", "3"),
        ):
            assert client.put(f"/api/v1/settings/{key}", json={"value": value}).status_code == 200

        after_items = client.get(
            "/api/v1/orders/shortlist", params={"include_skipped": True}
        ).json()["items"]
        after = after_items[0]

    assert after["verdict"] == "skip", after["reasons"]
    assert any("старше" in reason for reason in after["reasons"])


def test_every_decision_number_is_in_the_registry():
    """Числа, которые двигают вердикт, обязаны быть в реестре: иначе их не поменять в окне."""
    for key in (
        "min_description_chars",
        "budget_review_cap_rub",
        "min_draft_reply_chars",
        "match_score_review_threshold",
        "llm_score_crosscheck_delta",
        "llm_daily_budget_rub",
        "llm_price_in_rub_per_1m",
        "llm_price_out_rub_per_1m",
    ):
        assert key in RULES, f"правило {key} не описано в реестре"


def test_budget_rule_applies_when_profile_has_no_own_threshold(tmp_path):
    """Порог бюджета — одно правило из окна, если профиль своё требование не задал.

    Приоритет: профиль главнее правила (это требование человека), правило — значение
    по умолчанию. До шва в подборке жила третья копия порога (50 000 ₽ в коде).
    """
    app = create_app(_settings(tmp_path / "budget.db"))
    with TestClient(app) as client:
        login(client)
        # Профиль без собственного порога: иначе правило не должно иметь силы.
        profile = client.get("/api/v1/profiles/active").json()
        preferences = dict(profile.get("preferences") or {})
        preferences.pop("min_budget_rub", None)
        preferences.pop("min_budget", None)
        assert client.patch(
            f"/api/v1/profiles/{profile['id']}", json={"preferences": preferences}
        ).status_code == 200

        client.post(
            "/api/v1/orders",
            json=_payload(external_id="budget-1", budget_min=80000, budget_max=90000),
        )
        before = client.get("/api/v1/orders/shortlist").json()["items"]
        assert before and before[0]["verdict"] == "take", before

        assert client.put(
            "/api/v1/settings/min_order_budget_rub", json={"value": "100000"}
        ).status_code == 200

        after = client.get(
            "/api/v1/orders/shortlist", params={"include_skipped": True}
        ).json()["items"]

    assert after[0]["verdict"] == "skip", after[0]["reasons"]
    assert any("ниже порога" in reason for reason in after[0]["reasons"])


def test_profile_threshold_beats_the_rule(tmp_path):
    """Требование человека главнее значения из окна — иначе правило перезапишет профиль."""
    app = create_app(_settings(tmp_path / "profile-wins.db"))
    with TestClient(app) as client:
        login(client)
        profile = client.get("/api/v1/profiles/active").json()
        preferences = dict(profile.get("preferences") or {})
        preferences["min_budget_rub"] = 20000
        assert client.patch(
            f"/api/v1/profiles/{profile['id']}", json={"preferences": preferences}
        ).status_code == 200
        client.post(
            "/api/v1/orders",
            json=_payload(external_id="budget-2", budget_min=80000, budget_max=90000),
        )
        assert client.put(
            "/api/v1/settings/min_order_budget_rub", json={"value": "100000"}
        ).status_code == 200
        items = client.get("/api/v1/orders/shortlist").json()["items"]

    assert items and items[0]["verdict"] == "take", items


def test_settings_history_records_which_pack_the_value_belongs_to(tmp_path):
    """Значение принадлежит пакету: через месяц иначе не понять, чья это ставка."""
    app = create_app(_settings(tmp_path / "pack.db"))
    with TestClient(app) as client:
        login(client)
        assert client.put(
            "/api/v1/settings/min_rate_rub_per_hour", json={"value": "3000"}
        ).status_code == 200
        assert client.put("/api/v1/settings/pack_id", json={"value": "support"}).status_code == 200
        assert client.put(
            "/api/v1/settings/target_week_rub", json={"value": "90000"}
        ).status_code == 200
        history = client.get("/api/v1/settings/history").json()

    by_key = {row["key"]: row for row in history}
    assert by_key["min_rate_rub_per_hour"]["pack_id"] == "freelance"
    assert by_key["pack_id"]["pack_id"] == "support", "смена пакета записывается под новым пакетом"
    assert by_key["target_week_rub"]["pack_id"] == "support"
