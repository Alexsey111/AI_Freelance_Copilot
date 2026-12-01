"""Приёмка «денежной» части этапа 2: расход в записи, лимит, TTL журнала.

Проверяется снаружи, через API и базу, а не по внутренним счётчикам:
  * у каждого анализа есть свои токены и стоимость, сумма за день сходится с ручным пересчётом;
  * дневной лимит останавливает вызовы модели, а не только пишет предупреждение;
  * прогон закрывается суммой по своим же анализам;
  * сырой ответ модели хранится только когда он объясняет ошибку;
  * журнал действий чистится по сроку хранения и только по нему.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.models.analysis import AnalysisResult, Recommendation
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.infrastructure.database.database import Database
from app.infrastructure.database.repositories.audit_repository import AuditRepository
from app.infrastructure.llm.base import LLMInvalidResponseError
from app.main import create_app
from tests.auth_helpers import login

PRICE_IN = 100.0
PRICE_OUT = 300.0
RAW = '{"match_score": 0.9, "recommendation": "apply", "reason": "подходит"}'


def _settings(db_path: Path, **extra) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        llm_provider="mock",
        min_description_chars=40,
        llm_price_in_rub_per_1m=PRICE_IN,
        llm_price_out_rub_per_1m=PRICE_OUT,
        **extra,
    )


def _payload(**extra) -> dict:
    data = {
        "title": "Автоматизация разбора заявок",
        "description": (
            "Нужен разбор входящих заявок по правилам: бюджет, срок, конкуренция. "
            "Уведомление в почту, отчёт за неделю."
        ),
        "budget_min": 60000,
        "budget_max": 90000,
        "source": "flru",
        "external_id": "money-001",
    }
    data.update(extra)
    return data


class _RawProvider:
    """Отдаёт валидный результат и оставляет сырой ответ — чтобы проверить, что он не пишется."""

    name = "raw-fake"
    model = "raw-model"
    prompt_version = "test"
    last_attempts = 1

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.last_usage: dict = {}
        self.last_raw_output: str | None = None

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        self.calls.append(order.id or 0)
        self.last_usage = {"tokens_in": 1000, "tokens_out": 200}
        self.last_raw_output = RAW
        return AnalysisResult(
            match_score=0.9,
            recommendation=Recommendation.APPLY,
            reason="подходит",
            matched_skills=["Python"],
            missing_skills=[],
            draft_reply="Здравствуйте! Готов взяться.",
            needs_review=False,
            review_reason=None,
        )


class _BadJsonProvider(_RawProvider):
    """Модель ответила мусором: сырой ответ нужен человеку, значит хранится."""

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        self.calls.append(order.id or 0)
        self.last_usage = {"tokens_in": 1000, "tokens_out": 200}
        self.last_raw_output = "не json, а текст"
        raise LLMInvalidResponseError('Модель вернула "не json" вместо JSON')


def test_analysis_stores_tokens_and_cost_and_day_total_matches(tmp_path):
    app = create_app(_settings(tmp_path / "usage.db"))
    with TestClient(app) as client:
        login(client)
        costs = []
        for n in range(3):
            order_id = client.post(
                "/api/v1/orders", json=_payload(external_id=f"usage-{n}")
            ).json()["id"]
            assert client.post(f"/api/v1/orders/{order_id}/analyze", json={}).status_code == 200
            analysis = client.get(f"/api/v1/orders/{order_id}/analysis").json()
            costs.append(analysis)
        metrics = client.get("/api/v1/metrics").json()

    for analysis in costs:
        assert analysis["tokens_in"] and analysis["tokens_out"]
        expected = (
            analysis["tokens_in"] * PRICE_IN + analysis["tokens_out"] * PRICE_OUT
        ) / 1_000_000
        assert analysis["cost_rub"] == pytest.approx(expected, rel=1e-9), (
            "стоимость в записи не воспроизводится из токенов и прайса"
        )

    assert metrics["spent_today_analyses"] == 3
    assert metrics["spent_today_priced"] == 3
    assert metrics["spent_today_rub"] == pytest.approx(sum(a["cost_rub"] for a in costs), rel=1e-9)
    assert metrics["daily_budget_rub"] == 0.0, "по умолчанию лимита нет"
    assert metrics["budget_exhausted"] is False


def test_daily_limit_stops_the_call_and_does_not_leave_order_in_progress(tmp_path):
    """Лимит — это остановка, а не запись в журнал «мы бы остановились»."""
    app = create_app(_settings(tmp_path / "limit.db"))
    with TestClient(app) as client:
        login(client)
        first = client.post("/api/v1/orders", json=_payload(external_id="limit-1")).json()["id"]
        assert client.post(f"/api/v1/orders/{first}/analyze", json={}).status_code == 200
        spent = client.get(f"/api/v1/orders/{first}/analysis").json()["cost_rub"]
        assert spent and spent > 0

        # Лимит ставим ниже уже израсходованного: следующий вызов обязан быть остановлен.
        limit = round(spent * 0.5, 6)
        assert client.put(
            "/api/v1/settings/llm_daily_budget_rub", json={"value": str(limit)}
        ).status_code == 200

        second = client.post("/api/v1/orders", json=_payload(external_id="limit-2")).json()["id"]
        provider = app.state.llm_provider
        calls_before = len(provider.calls)
        blocked = client.post(f"/api/v1/orders/{second}/analyze", json={})

        metrics = client.get("/api/v1/metrics").json()
        order_after = client.get(f"/api/v1/orders/{second}").json()
        audit = client.get("/api/v1/audit", params={"page_size": 50}).json()["items"]

    assert blocked.status_code == 429
    assert "лимит" in blocked.json()["detail"].lower()
    assert blocked.headers.get("Retry-After")
    assert len(provider.calls) == calls_before, "в модель не должно уйти ни одного вызова"
    assert order_after["status"] != "analyzing", "заявка не должна остаться в обработке"
    assert metrics["budget_exhausted"] is True
    assert metrics["spent_today_analyses"] == 1, "отказ по лимиту не создаёт анализ"
    assert any(
        row["action"] == "analyze_order" and "лимит" in (row.get("error") or "").lower()
        for row in audit
    ), "отказ по лимиту должен быть в журнале действий"


def test_run_total_is_sum_of_its_own_analyses(tmp_path):
    app = create_app(_settings(tmp_path / "run.db"))
    with TestClient(app) as client:
        login(client)
        run_id = client.post("/api/v1/runs", json={"kind": "manual"}).json()["run_id"]
        headers = {"X-Run-Id": str(run_id)}
        costs = []
        for n in range(2):
            order_id = client.post(
                "/api/v1/orders", json=_payload(external_id=f"run-{n}"), headers=headers
            ).json()["id"]
            assert (
                client.post(f"/api/v1/orders/{order_id}/analyze", json={}, headers=headers).status_code
                == 200
            )
            costs.append(client.get(f"/api/v1/orders/{order_id}/analysis").json())
        finished = client.post(f"/api/v1/runs/{run_id}/finish", json={"status": "done"}).json()

    assert finished["orders_total"] == 2
    assert finished["cost_rub"] == pytest.approx(sum(a["cost_rub"] for a in costs), rel=1e-9)
    assert finished["tokens_in"] == sum(a["tokens_in"] for a in costs)
    assert finished["tokens_out"] == sum(a["tokens_out"] for a in costs)


def test_raw_output_is_not_stored_on_success_but_is_kept_on_error(tmp_path):
    good = create_app(_settings(tmp_path / "raw-ok.db"), llm_provider=_RawProvider())
    with TestClient(good) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload(external_id="raw-ok")).json()["id"]
        assert client.post(f"/api/v1/orders/{order_id}/analyze", json={}).status_code == 200
        ok_analysis = client.get(f"/api/v1/orders/{order_id}/analysis").json()

    bad = create_app(_settings(tmp_path / "raw-bad.db"), llm_provider=_BadJsonProvider())
    with TestClient(bad) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload(external_id="raw-bad")).json()["id"]
        assert client.post(f"/api/v1/orders/{order_id}/analyze", json={}).status_code == 200
        bad_analysis = client.get(f"/api/v1/orders/{order_id}/analysis").json()

    assert ok_analysis["raw_output"] is None, "успешный ответ модели не хранится: результат уже в полях"
    assert ok_analysis["cost_rub"] and ok_analysis["cost_rub"] > 0
    assert bad_analysis["raw_output"] == "не json, а текст", "сырой ответ при ошибке нужен человеку"
    assert bad_analysis["error"]


def test_audit_purge_removes_only_rows_older_than_ttl(tmp_path):
    db_path = tmp_path / "audit.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_all()
    old = datetime.now(UTC) - timedelta(days=120)
    fresh = datetime.now(UTC) - timedelta(days=2)

    conn = sqlite3.connect(db_path)
    try:
        for stamp, action in ((old.isoformat(), "old_row"), (fresh.isoformat(), "fresh_row")):
            conn.execute(
                "INSERT INTO audit_runs (action, status, created_at) VALUES (?, 'success', ?)",
                (action, stamp),
            )
        conn.commit()
    finally:
        conn.close()

    session = database.new_session()
    try:
        repository = AuditRepository(session)
        assert repository.count_all() == 2
        cutoff = datetime.now(UTC) - timedelta(days=90)
        assert repository.count_older_than(cutoff) == 1
        removed = repository.purge_older_than(cutoff)
        session.commit()
        left = [row[0] for row in session.execute(
            __import__("sqlalchemy").text("SELECT action FROM audit_runs")
        )]
    finally:
        session.close()
        database.dispose()

    assert removed == 1
    assert left == ["fresh_row"], "свежие записи журнала удалять нельзя"
