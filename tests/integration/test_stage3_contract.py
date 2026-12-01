"""Приёмка контракта ответа модели (этап 3, пункт 2).

Главное утверждение: пакет, у которого нет фрилансовых полей, проходит сквозной прогон.
До конверта `AnalysisResult` с `extra="forbid"` принимал только `match_score`,
`draft_reply` и `recommendation`, поэтому любой другой домен получал
`LLMInvalidResponseError` на каждой заявке — и это выглядело как «модель не справилась».
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.models.analysis import AnalysisResult, DecisionEnvelope, Recommendation
from app.domain.pack import PackSpec, pack_by_id, register_pack
from app.infrastructure.llm.base import LLMInvalidResponseError, parse_analysis_result
from app.main import create_app
from tests.auth_helpers import login

SUPPORT_PACK = register_pack(
    PackSpec(
        id="support",
        label="Поддержка",
        decision_map={
            "reply": Recommendation.APPLY,
            "escalate": Recommendation.REVIEW,
            "close": Recommendation.SKIP,
        },
        required_payload=("ticket_id", "summary"),
        review_decision="escalate",
        # У поддержки решение — вердикт, а не текст отклика, и профиль исполнителя
        # ни при чём: правила «нужен черновик» и «сверь с профилем» к ней не относятся.
        requires_draft=False,
        uses_profile_matching=False,
    )
)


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
            "REST API, Docker, работа с PostgreSQL. Бюджет фиксированный, срок 3 недели."
        ),
        "budget_min": 60000,
        "budget_max": 90000,
        "source": "flru",
        "external_id": "contract-001",
    }
    data.update(extra)
    return data


class EnvelopeProvider:
    """Провайдер другого пакета: фрилансовых полей в ответе нет вообще."""

    name = "envelope-fake"
    model = "envelope-model"
    prompt_version = "test"
    last_attempts = 1

    def __init__(self, decision: str = "reply", payload: dict | None = None) -> None:
        self.decision = decision
        self.extra_payload = payload or {"ticket_id": "T-17", "summary": "клиент не входит"}
        self.last_usage = {"tokens_in": 900, "tokens_out": 100}
        self.last_raw_output = json.dumps(
            {
                "decision": self.decision,
                "reason": "тикет про доступ",
                "needs_review": False,
                "confidence": 0.8,
                "payload": self.extra_payload,
            },
            ensure_ascii=False,
        )

    async def analyze_order(self, order, profile) -> AnalysisResult:
        return parse_analysis_result(self.last_raw_output, pack=SUPPORT_PACK)


def test_other_pack_payload_is_projected_without_freelance_fields():
    raw = json.dumps(
        {
            "decision": "reply",
            "reason": "простой вопрос про доступ",
            "needs_review": False,
            "confidence": 0.8,
            "payload": {"ticket_id": "T-17", "summary": "клиент не входит", "draft_reply": "Ответ"},
        }
    )
    result = parse_analysis_result(raw, pack=SUPPORT_PACK)

    assert result.recommendation is Recommendation.APPLY
    # Уверенность модели не подменяет скор соответствия: это разные вещи
    # («модель уверена» ≠ «заявка подходит профилю»).
    assert result.match_score is None
    assert result.draft_reply == "Ответ"
    assert result.payload["ticket_id"] == "T-17"


def test_unknown_decision_for_pack_is_an_error_not_a_silent_skip():
    raw = json.dumps(
        {
            "decision": "apply",
            "reason": "фрилансовый вердикт в пакете поддержки",
            "needs_review": False,
            "payload": {"ticket_id": "T-1", "summary": "x"},
        }
    )
    with pytest.raises(LLMInvalidResponseError) as exc:
        parse_analysis_result(raw, pack=SUPPORT_PACK)
    assert "не знает вердикт" in str(exc.value)


def test_missing_required_payload_field_is_an_error():
    raw = json.dumps(
        {
            "decision": "reply",
            "reason": "без ticket_id",
            "needs_review": False,
            "payload": {"summary": "есть, а номера нет"},
        }
    )
    with pytest.raises(LLMInvalidResponseError) as exc:
        parse_analysis_result(raw, pack=SUPPORT_PACK)
    assert "требует поле" in str(exc.value)


def test_legacy_flat_answer_still_parses():
    """Старые промпты и сохранённые ответы не должны ломаться от нового контракта."""
    raw = json.dumps(
        {
            "match_score": 0.7,
            "recommendation": "apply",
            "reason": "подходит",
            "matched_skills": ["Python"],
            "missing_skills": [],
            "draft_reply": "Здравствуйте! Готов взяться.",
            "needs_review": False,
            "review_reason": None,
        }
    )
    result = parse_analysis_result(raw)
    assert result.recommendation is Recommendation.APPLY
    assert result.match_score == pytest.approx(0.7)


def test_escalation_forces_review_even_when_model_says_otherwise():
    envelope = DecisionEnvelope(
        decision="escalate",
        reason="нужен старший инженер",
        needs_review=False,
        payload={"ticket_id": "T-9", "summary": "сложный"},
    )
    result = AnalysisResult.from_envelope(envelope, SUPPORT_PACK)

    assert result.needs_review is True, "вердикт пакета «эскалация» не может уйти без человека"
    assert result.recommendation is Recommendation.REVIEW
    assert result.draft_reply is None


def test_second_pack_runs_end_to_end_through_api(tmp_path):
    """Сквозной прогон пакета поддержки: 200, вердикт пакета, payload сохранён."""
    provider = EnvelopeProvider()
    app = create_app(_settings(tmp_path / "support.db"), llm_provider=provider)
    with TestClient(app) as client:
        login(client)
        profile = client.get("/api/v1/profiles/active").json()
        preferences = dict(profile.get("preferences") or {})
        preferences["pack_id"] = "support"
        assert client.patch(
            f"/api/v1/profiles/{profile['id']}", json={"preferences": preferences}
        ).status_code == 200

        order_id = client.post("/api/v1/orders", json=_payload()).json()["id"]
        analyzed = client.post(f"/api/v1/orders/{order_id}/analyze", json={})
        analysis = client.get(f"/api/v1/orders/{order_id}/analysis").json()

    assert analyzed.status_code == 200, analyzed.text
    assert analyzed.json()["result"]["recommendation"] == "apply"
    assert analysis["needs_review"] is False
    assert analysis["payload"]["ticket_id"] == "T-17", "данные пакета обязаны сохраняться"


def test_unknown_pack_falls_back_to_default_instead_of_crashing():
    assert pack_by_id("нет-такого") is pack_by_id("freelance")
