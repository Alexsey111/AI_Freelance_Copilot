"""Приёмка урока 3 на уровне API: строка журнала, цена вызова, судьба заявки.

Проверяется то, что видно снаружи, без чтения внутренностей:
  * на каждый вызов модели есть строка журнала из пяти полей;
  * стоимость вызова хранится в аудите и сходится с прайсом из настроек;
  * ошибка провайдера возвращает заявку в очередь, ошибка запроса — человеку.
"""

from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.models.analysis import AnalysisResult
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.infrastructure.llm.base import (
    LLMTimeoutError,
    LLMUnavailableError,
)
from app.main import create_app
from tests.auth_helpers import login

PRICE_IN = 100.0  # ₽ за миллион входных токенов
PRICE_OUT = 300.0  # ₽ за миллион выходных
LOG_FIELDS = ("request_id", "model", "duration_ms", "status", "cost_rub")


class _Http400(Exception):
    def __init__(self) -> None:
        super().__init__("HTTP 400")
        self.status_code = 400


class FailingProvider:
    """Падает заданной ошибкой; причина задаётся отдельно (как у настоящего SDK)."""

    name = "fake"
    model = "fake-model"
    prompt_version = "test"
    last_raw_output = None
    last_attempts = 1
    last_usage: dict = {}

    def __init__(self, error: Exception, cause: Exception | None = None) -> None:
        self.error = error
        self.cause = cause

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        if self.cause is not None:
            raise self.error from self.cause
        raise self.error


def _settings(db_path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        llm_provider="mock",
        min_description_chars=40,
        llm_price_in_rub_per_1m=PRICE_IN,
        llm_price_out_rub_per_1m=PRICE_OUT,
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
        "external_id": "lesson3-001",
    }
    data.update(extra)
    return data


def _audit_analyze_rows(client) -> list[dict]:
    rows = client.get("/api/v1/audit", params={"page_size": 200}).json()["items"]
    return [
        json.loads(row["output"])
        for row in rows
        if row["action"] == "analyze_order" and row.get("output")
    ]


def test_every_call_writes_a_log_line_with_five_fields(tmp_path, caplog):
    app = create_app(_settings(tmp_path / "log.db"))
    caplog.set_level(logging.INFO, logger="llm.call")
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        assert client.post(f"/api/v1/orders/{order_id}/analyze", json={}).status_code == 200

    lines = [record.getMessage() for record in caplog.records if record.name == "llm.call"]
    assert len(lines) == 1
    payload = json.loads(lines[0].removeprefix("llm_call "))
    for field in LOG_FIELDS:
        assert field in payload, f"в строке журнала нет поля {field}"
    assert payload["status"] == "ok"
    assert payload["model"] == "mock-model"
    assert payload["request_id"].startswith("req-")
    assert payload["cost_rub"] > 0


def test_cost_is_stored_and_matches_price_of_tokens(tmp_path):
    """20 разборов: сумма из аудита воспроизводится из сохранённых токенов и прайса.

    Проверяется не «1,37 ₽», а воспроизводимость: рубли = токены × прайс, и оба множителя
    лежат в той же записи. Другая модель или другой тариф дадут другое число при том же коде.
    """
    app = create_app(_settings(tmp_path / "cost.db"))
    with TestClient(app) as client:
        login(client)
        for n in range(20):
            order_id = client.post(
                "/api/v1/orders", json=_payload(external_id=f"lesson3-{n:03d}")
            ).json()["id"]
            assert client.post(f"/api/v1/orders/{order_id}/analyze", json={}).status_code == 200
        rows = _audit_analyze_rows(client)

    assert len(rows) == 20
    assert all(row["cost_rub"] is not None for row in rows)
    assert all(row["price_in_rub_per_1m"] == PRICE_IN for row in rows)
    assert all(row["price_out_rub_per_1m"] == PRICE_OUT for row in rows)
    stored = sum(row["cost_rub"] for row in rows)
    by_price = sum(
        (row["tokens_in"] * row["price_in_rub_per_1m"] + row["tokens_out"] * row["price_out_rub_per_1m"])
        / 1_000_000
        for row in rows
    )
    assert stored == pytest.approx(by_price, rel=1e-9)
    assert stored > 0


def test_without_price_cost_is_null_and_price_fields_are_null(tmp_path):
    """Прайс не задан — стоимость `null`, а не ноль: число не подменяется «бесплатно»."""
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{(tmp_path / 'noprice.db').as_posix()}",
        llm_provider="mock",
        min_description_chars=40,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        client.post(f"/api/v1/orders/{order_id}/analyze", json={})
        rows = _audit_analyze_rows(client)

    assert rows[-1]["cost_rub"] is None
    assert rows[-1]["price_in_rub_per_1m"] is None
    assert rows[-1]["tokens_in"] is not None  # токены есть всегда, цена — только с прайсом


def test_provider_error_returns_order_to_queue_and_records_cost_field(tmp_path):
    provider = FailingProvider(LLMTimeoutError("LLM timeout: провайдер не ответил вовремя"))
    app = create_app(_settings(tmp_path / "timeout.db"), llm_provider=provider)
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        analyzed = client.post(f"/api/v1/orders/{order_id}/analyze", json={}).json()
        rows = _audit_analyze_rows(client)

    assert analyzed["order_status"] == "analysis_failed"
    assert rows[-1]["retry_allowed"] is True
    assert "cost_rub" in rows[-1]  # цена упавшей попытки тоже фиксируется (может быть null)


def test_bad_request_is_sent_to_human_and_not_requeued(tmp_path):
    """400 не исправится повтором: заявка идёт человеку, из очереди «разобрать» уходит."""
    provider = FailingProvider(LLMUnavailableError("Провайдер LLM недоступен: HTTP 400"), _Http400())
    app = create_app(_settings(tmp_path / "badrq.db"), llm_provider=provider)
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        analyzed = client.post(f"/api/v1/orders/{order_id}/analyze", json={}).json()
        rows = _audit_analyze_rows(client)

    assert analyzed["order_status"] == "needs_review"
    assert rows[-1]["retry_allowed"] is False
