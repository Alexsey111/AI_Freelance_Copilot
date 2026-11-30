"""Приёмка этапа 0 «Надёжность записи и дешёвые предохранители» (docs/ПЛАН-ПРОДУКТА.md).

Каждый тест — это критерий приёмки из плана, а не пересказ кода:

1. WAL + busy_timeout на файловой базе.
2. Два писателя одновременно — ноль `database is locked`.
3. Статус `analyzing` зафиксирован ДО вызова модели (второй писатель не ждёт).
4. Процесс упал на середине разбора — заявка не считается разобранной и берётся повторно.
5. Двойной POST с одним external_id даёт одну заявку (в т.ч. при проигранной гонке проверки).
6. Упавший анализ виден как `error` в последнем анализе и заявка попадает в фильтр «разобрать».
7. В аудите нет строки `sk-`, а по имени маскируются access_token/api-key.
8. Один 429 не валит разбор: три попытки, счётчик попыток виден.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.models.analysis import AnalysisResult, Recommendation
from app.domain.models.order import Order
from app.domain.models.profile import Profile
from app.infrastructure.database.database import Database
from app.infrastructure.llm.base import LLMInvalidResponseError, LLMUnavailableError
from app.infrastructure.llm.openai_adapter import OpenAIProvider
from app.main import create_app
from tests.auth_helpers import login


class FailingProvider:
    """Провайдер, который падает на каждом вызове (сеть/лимит)."""

    name = "fake"
    model = "fake-model"
    prompt_version = "test"
    last_raw_output = None
    last_attempts = 3

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        raise self.error


class ReadingProvider:
    """Во время «вызова модели» читает заявку ДРУГИМ соединением и пробует записать.

    Старое поведение: транзакция держится весь вызов, второй писатель получает
    `database is locked`. Новое: статус analyzing закоммичен, писатель проходит.
    """

    name = "reading"
    model = "reading-model"
    prompt_version = "test"
    last_raw_output = None
    last_attempts = 1

    def __init__(self, db_path) -> None:
        self.db_path = db_path
        self.seen_status: str | None = None
        self.second_writer_ok = False

    async def analyze_order(self, order: Order, profile: Profile) -> AnalysisResult:
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            row = conn.execute("SELECT status FROM orders WHERE id = ?", (order.id,)).fetchone()
            self.seen_status = row[0] if row else None
            # Второй писатель: ровно то, что делает n8n или журнал.
            conn.execute(
                "INSERT INTO audit_runs (action, status, created_at) "
                "VALUES ('second_writer', 'success', datetime('now'))"
            )
            conn.commit()
            self.second_writer_ok = True
        finally:
            conn.close()
        return AnalysisResult(
            match_score=0.9,
            recommendation=Recommendation.APPLY,
            reason="Подходит",
            matched_skills=["python"],
            missing_skills=[],
            draft_reply="Здравствуйте! По вашему проекту предлагаю план работ и сроки.",
            needs_review=False,
            review_reason=None,
        )


async def _unused() -> None:  # pragma: no cover
    return None


def _settings(db_path) -> Settings:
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
            "REST API, Docker, работа с PostgreSQL. Бюджет фиксированный, срок 3 недели."
        ),
        "budget_min": 30000,
        "budget_max": 50000,
        "source": "flru",
        "external_id": "stage0-001",
    }
    data.update(extra)
    return data


def test_sqlite_file_uses_wal_and_busy_timeout(tmp_path):
    db_path = tmp_path / "wal.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_all()
    with database.session() as session:
        journal = session.connection().exec_driver_sql("PRAGMA journal_mode").scalar()
        busy = session.connection().exec_driver_sql("PRAGMA busy_timeout").scalar()
        sync = session.connection().exec_driver_sql("PRAGMA synchronous").scalar()
    database.dispose()

    assert str(journal).lower() == "wal"
    assert int(busy) == 15000
    assert int(sync) == 1  # NORMAL


def test_second_writer_does_not_get_database_is_locked(tmp_path):
    """Долгая запись в одном соединении не блокирует второго писателя насмерть."""
    db_path = tmp_path / "writers.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_all()
    database.dispose()

    errors: list[Exception] = []
    started = threading.Event()

    def long_writer() -> None:
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO audit_runs (action, status, created_at) "
                "VALUES ('long', 'success', datetime('now'))"
            )
            started.set()
            time.sleep(0.8)  # «долгая транзакция», как при вызове модели до фикса
            conn.commit()
        finally:
            conn.close()

    def second_writer() -> None:
        started.wait(timeout=5)
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute(
                "INSERT INTO audit_runs (action, status, created_at) "
                "VALUES ('second', 'success', datetime('now'))"
            )
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - именно это и проверяем
            errors.append(exc)
        finally:
            conn.close()

    first = threading.Thread(target=long_writer)
    second = threading.Thread(target=second_writer)
    first.start()
    second.start()
    first.join(timeout=30)
    second.join(timeout=30)

    assert errors == [], f"второй писатель упал: {errors}"
    conn = sqlite3.connect(db_path)
    try:
        actions = {row[0] for row in conn.execute("SELECT action FROM audit_runs")}
    finally:
        conn.close()
    assert actions == {"long", "second"}


def test_analyzing_status_is_committed_before_model_call(tmp_path):
    db_path = tmp_path / "analyzing.db"
    provider = ReadingProvider(db_path)
    app = create_app(_settings(db_path), llm_provider=provider)
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        response = client.post(f"/api/v1/orders/{order_id}/analyze", json={})

    assert response.status_code == 200, response.text
    # Второе соединение видело analyzing и успело записать — значит, транзакция короткая.
    assert provider.seen_status == "analyzing"
    assert provider.second_writer_ok


def test_crashed_analysis_is_retried_not_marked_done(tmp_path):
    """Упавший посреди разбора процесс оставляет заявку в analyzing, а не в «разобрано»."""
    db_path = tmp_path / "crash.db"
    app = create_app(_settings(db_path), llm_provider=FailingProvider(RuntimeError("boom")))
    with TestClient(app, raise_server_exceptions=False) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        crashed = client.post(f"/api/v1/orders/{order_id}/analyze", json={})
        # Провод умер, но база осталась: заявка видна и снова берётся в разбор.
        conn = sqlite3.connect(db_path)
        try:
            status = conn.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()[0]
            analyses = conn.execute(
                "SELECT count(*) FROM analyses WHERE order_id = ?", (order_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert crashed.status_code >= 500
        assert status == "analyzing"
        assert analyses == 0

        # Второй запуск на живом провайдере доводит заявку до решения.
        app.state.llm_provider = __import__(
            "app.infrastructure.llm.mock_adapter", fromlist=["MockProvider"]
        ).MockProvider()
        retried = client.post(f"/api/v1/orders/{order_id}/analyze", json={})
        assert retried.status_code == 200, retried.text
        detail = client.get(f"/api/v1/orders/{order_id}").json()
        assert detail["status"] in {"analyzed", "needs_review"}
        assert detail["latest_analysis"] is not None


def test_duplicate_post_returns_same_order(tmp_path):
    db_path = tmp_path / "dup.db"
    app = create_app(_settings(db_path))
    with TestClient(app) as client:
        login(client)
        first = client.post("/api/v1/orders", json=_payload())
        second = client.post("/api/v1/orders", json=_payload())
        listed = client.get("/api/v1/orders").json()

    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert listed["total"] == 1


def test_repository_wins_race_on_unique_key(tmp_path):
    """Проверка «до вставки» проиграна гонкой — UNIQUE + savepoint возвращают существующую."""
    db_path = tmp_path / "race.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_all()

    from app.domain.models.order import Order as DomainOrder
    from app.infrastructure.database.repositories.order_repository import OrderRepository

    first_session = database.new_session()
    repo = OrderRepository(first_session)
    created, is_new = repo.add_idempotent(
        DomainOrder(source="flru", external_id="race-1", title="Заявка", description="текст")
    )
    first_session.commit()
    assert is_new is True

    second_session = database.new_session()
    racing = OrderRepository(second_session)
    # Никакой проверки «до вставки» здесь нет: заявка уже есть, значит INSERT упрётся
    # в UNIQUE — это и есть проигранная гонка, которую ловит savepoint.
    same, created_now = racing.add_idempotent(
        DomainOrder(source="flru", external_id="race-1", title="Заявка-дубль", description="текст")
    )
    second_session.commit()

    assert created_now is False
    assert same.id == created.id
    with database.session() as session:
        total = session.connection().exec_driver_sql("SELECT count(*) FROM orders").scalar()
        unique_indexes = {
            row[1]
            for row in session.connection().exec_driver_sql("PRAGMA index_list('orders')").all()
            if row[2] == 1
        }
    database.dispose()
    assert total == 1
    assert "ux_orders_source_external" in unique_indexes


def test_failed_analysis_is_visible_and_picked_for_retry(tmp_path):
    db_path = tmp_path / "failed.db"
    app = create_app(
        _settings(db_path),
        llm_provider=FailingProvider(LLMUnavailableError("Провайдер LLM недоступен: 429")),
    )
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        analyzed = client.post(f"/api/v1/orders/{order_id}/analyze", json={})
        failed_list = client.get("/api/v1/orders", params={"status": "analysis_failed"}).json()

    assert analyzed.status_code == 200
    assert analyzed.json()["order_status"] == "analysis_failed"
    assert failed_list["total"] == 1
    latest = failed_list["items"][0]["latest_analysis"]
    assert latest["error"]  # агент отличает «упало» от «разобрано» по этому полю
    assert failed_list["items"][0]["analysis_attempts"] == 1


def test_invalid_json_still_goes_to_human_not_to_retry(tmp_path):
    """Невалидный JSON — модель ответила, значит это не сбой провайдера: человеку."""
    db_path = tmp_path / "badjson.db"
    app = create_app(
        _settings(db_path),
        llm_provider=FailingProvider(LLMInvalidResponseError("не json")),
    )
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        analyzed = client.post(f"/api/v1/orders/{order_id}/analyze", json={})

    assert analyzed.json()["order_status"] == "needs_review"


def test_audit_masks_secrets_by_value_and_by_name(tmp_path):
    db_path = tmp_path / "audit.db"
    error = "Провайдер вернул 401: Authorization: Bearer sk-live1234567890, token=abcdef123456"
    app = create_app(_settings(db_path), llm_provider=FailingProvider(LLMUnavailableError(error)))
    with TestClient(app) as client:
        login(client)
        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        client.post(f"/api/v1/orders/{order_id}/analyze", json={})
        rows = client.get("/api/v1/audit", params={"page_size": 50}).json()

    dumped = json.dumps(rows, ensure_ascii=False)
    assert "sk-live1234567890" not in dumped
    assert "abcdef123456" not in dumped
    assert "***" in dumped


class _FakeResponse:
    def __init__(self, content: str) -> None:
        self.choices = [type("Choice", (), {"message": type("Msg", (), {"content": content})()})()]
        self.usage = type("Usage", (), {"prompt_tokens": 100, "completion_tokens": 50})()


class _FakeCompletions:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    async def create(self, **_kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            error = RuntimeError("rate limit")
            error.status_code = 429  # type: ignore[attr-defined]
            raise error
        return _FakeResponse(
            json.dumps(
                {
                    "match_score": 0.9,
                    "recommendation": "apply",
                    "reason": "Подходит",
                    "matched_skills": ["python"],
                    "missing_skills": [],
                    "draft_reply": "Здравствуйте! Предлагаю план работ и сроки.",
                    "needs_review": False,
                    "review_reason": None,
                },
                ensure_ascii=False,
            )
        )


@pytest.mark.asyncio
async def test_provider_retries_429_and_reports_attempts():
    completions = _FakeCompletions(failures=2)
    client = type("Client", (), {"chat": type("Chat", (), {"completions": completions})()})()
    provider = OpenAIProvider(
        model="test-model", api_key=None, client=client, retry_backoff_s=0, max_attempts=3
    )
    result = await provider.analyze_order(
        Order(id=1, title="Заявка", description="Описание достаточно длинное для разбора"),
        Profile(id=1, name="Профиль", skills=["python"]),
    )

    assert completions.calls == 3
    assert provider.last_attempts == 3
    assert result.recommendation is not None
