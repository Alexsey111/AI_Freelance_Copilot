"""Приёмка пакета «входящие заявки» (этап 4).

Проверяется не «есть файл», а поведение продукта на данных заказчика:

* пакет читается из `pack.json`, а не собирается в коде;
* обращение без суммы, со стоп-словом, без обязательных полей и повтор уходят человеку
  **до** вызова модели — за них не платят;
* демо на 20 обращениях проходит целиком, карточки не содержат фрилансерских слов;
* правила пакета (SLA, окно дублей) берутся из `pack.json`, а не из констант кода;
* фриланс-пак при этом не сломан: те же заявки, тот же вердикт.
"""

from __future__ import annotations

import asyncio

import pytest

from app.config import Settings
from app.domain.card import forbidden_hits
from app.domain.demo_incoming import load_demo_requests, render_report, run_demo, summary
from app.domain.field_registry import load_registry
from app.domain.models.order import Order
from app.domain.pack import PackError, pack_by_id
from app.domain.pack_rules import normalize_title, pack_gate
from app.domain.rules import RULES
from app.domain.rules_provider import RulesProvider
from app.domain.services.analysis_service import AnalysisService
from app.domain.services.audit_service import AuditService
from app.infrastructure.database.database import Database
from app.infrastructure.database.repositories import (
    AnalysisRepository,
    AuditRepository,
    OrderRepository,
    ProfileRepository,
    RunRepository,
    SettingsRepository,
)
from app.infrastructure.llm.mock_adapter import MockProvider


def _pack():
    return pack_by_id("incoming-requests")


def _rules(pack=None) -> RulesProvider:
    return RulesProvider(settings=Settings(_env_file=None, app_env="test"), pack=(pack or _pack()).defaults)


def _order(**kwargs) -> Order:
    data = {
        "title": "Счёт на оплату за март",
        "description": "Прошу выставить счёт на оплату услуг за март по договору 14/22.",
        "client_name": "ООО «Ромашка»",
        "source": "email",
        "budget_min": 48000,
        "attributes": {"client": "ООО «Ромашка»", "channel": "email", "request_type": "бухгалтерия"},
    }
    data.update(kwargs)
    return Order(**data)


# --- пакет как данные ---------------------------------------------------


def test_pack_is_loaded_from_file_not_from_code():
    pack = _pack()
    assert pack.id == "incoming-requests"
    assert set(pack.decisions()) == {"accept", "decline", "escalate"}
    assert pack.review_decision == "escalate"
    assert pack.requires_draft is False
    assert pack.uses_profile_matching is False


def test_pack_vocabulary_speaks_the_customer_language():
    words = _pack().words()
    assert words["accept"] == "принять в работу"
    assert words["escalate"] == "передать человеку"
    assert "отклик" in _pack().forbidden_words()


def test_pack_rules_exist_in_the_engine():
    pack = _pack()
    unknown = [key for key in pack.rules if key not in RULES]
    assert not unknown, f"пакет ссылается на неизвестные правила: {unknown}"


def test_pack_defaults_beat_registry_defaults():
    """Значения из пакета работают: иначе `defaults` — мёртвый раздел файла."""
    rules = _rules()
    assert rules.integer("sla_response_hours") == 4
    assert rules.integer("duplicate_window_hours") == 72
    assert "бесплатно" in rules.text("stop_words")


def test_broken_pack_file_is_an_error_not_silence(tmp_path, monkeypatch):
    import app.domain.pack as module

    broken = tmp_path / "packs" / "incoming-requests"
    broken.mkdir(parents=True)
    (broken / "pack.json").write_text("{ битый json", encoding="utf-8")
    monkeypatch.setattr(module, "PACKS_DIR", tmp_path / "packs")
    module.PACKS.pop("incoming-requests", None)
    module.load_pack.cache_clear()
    try:
        with pytest.raises(PackError):
            module.load_pack("incoming-requests")
    finally:
        module.PACKS.pop("incoming-requests", None)
        module.load_pack.cache_clear()


# --- гейт до модели -----------------------------------------------------


def test_stop_word_goes_to_human_before_the_model():
    verdict = pack_gate(
        _order(description="Помогите настроить. Сделайте бесплатно, денег нет.", budget_min=0),
        _pack(),
        _rules(),
    )
    assert verdict is not None
    assert verdict.rule == "stop_word"
    assert verdict.recommendation.value == "review"


def test_missing_amount_follows_the_rule_value():
    order = _order(budget_min=None, attributes={"client": "X", "channel": "form", "request_type": "продажи"})
    verdict = pack_gate(order, _pack(), _rules())
    assert verdict is not None and verdict.rule == "missing_amount"
    assert verdict.decision == "escalate"

    pack = _pack()
    accepting = RulesProvider(settings=Settings(_env_file=None, app_env="test"), pack={**pack.defaults, "missing_amount_decision": "accept"})
    assert pack_gate(order, pack, accepting).decision == "accept"


def test_missing_required_field_is_named_in_the_reason():
    order = _order(budget_min=10000, attributes={"client": "X"})
    verdict = pack_gate(order, _pack(), _rules())
    assert verdict is not None and verdict.rule == "missing_fields"
    assert "Канал" in verdict.reason or "Тип обращения" in verdict.reason


def test_duplicate_is_escalated_with_the_first_number():
    verdict = pack_gate(_order(), _pack(), _rules(), duplicate_of=7)
    assert verdict is not None and verdict.rule == "duplicate"
    assert "№7" in verdict.reason


def test_title_prefixes_do_not_hide_a_duplicate():
    assert normalize_title("Повторно: счёт за март") == normalize_title("счёт за март")
    assert normalize_title("Re: Счёт за март") == normalize_title("Счёт за март")
    assert normalize_title("Счёт за апрель") != normalize_title("Счёт за март")


def test_freelance_pack_is_not_affected_by_intake_gate():
    """Гейт входящих заявок не должен трогать фриланс: там свои правила."""
    freelance = pack_by_id(None)
    verdict = pack_gate(_order(budget_min=None), freelance, _rules(freelance))
    assert verdict is None or verdict.rule == "duplicate"


# --- демо на 20 обращениях ---------------------------------------------


@pytest.fixture()
def service(tmp_path):
    database = Database(f"sqlite:///{(tmp_path / 'demo.db').as_posix()}")
    database.create_all()
    session = database.new_session()
    profiles = ProfileRepository(session)
    profiles.ensure_default()
    rules = RulesProvider(
        repository=SettingsRepository(session),
        settings=Settings(_env_file=None, app_env="test"),
        pack=_pack().defaults,
    )
    svc = AnalysisService(
        order_repository=OrderRepository(session),
        profile_repository=profiles,
        analysis_repository=AnalysisRepository(session),
        audit_service=AuditService(AuditRepository(session)),
        llm_provider=MockProvider(),
        settings=Settings(_env_file=None, app_env="test"),
        run_repository=RunRepository(session),
        rules=rules,
    )
    try:
        yield svc, OrderRepository(session), session
    finally:
        database.dispose()


def test_demo_dataset_has_twenty_requests():
    requests = load_demo_requests()
    assert len(requests) == 20
    assert {item["channel"] for item in requests} >= {"email", "telegram", "form"}


def test_demo_runs_end_to_end_without_freelance_words(service):
    svc, orders, session = service
    results = asyncio.run(run_demo(svc, orders))
    session.commit()

    assert len(results) == 20
    data = summary(results)
    assert data["total"] == 20
    assert data["forbidden_words"] == [], f"в карточках чужие слова: {data['forbidden_words']}"
    # Осмысленное распределение: не «всё принять» и не «всё человеку».
    assert data["by_decision"].get("apply", 0) >= 8
    assert data["by_decision"].get("review", 0) >= 3


def test_demo_escalates_requests_that_need_a_human(service):
    svc, orders, session = service
    results = asyncio.run(run_demo(svc, orders))
    session.commit()

    by_title = {item.title: item for item in results}
    assert by_title["Сделайте бесплатно, мы маленькая компания"].decision == "review"
    assert by_title["Повторно: счёт на оплату за март"].decision == "review"
    assert by_title["Хотим обсудить сотрудничество"].decision == "review"


def test_demo_report_is_written_in_customer_words(service):
    svc, orders, session = service
    results = asyncio.run(run_demo(svc, orders))
    session.commit()
    report = render_report(results)

    assert "Принято:" in report
    assert "Передано человеку:" in report
    assert "отклик" not in report.lower()
    assert "ставка ₽/час" not in report.lower()
    assert report.count("Заявка №") == 20


def test_card_of_intake_pack_never_mentions_freelance(service):
    svc, orders, session = service
    results = asyncio.run(run_demo(svc, orders))
    session.commit()
    pack = _pack()
    for item in results:
        assert forbidden_hits(item.card, pack) == []


def test_demo_does_not_spend_money_on_gated_requests(service):
    """Обращение, отданное человеку гейтом, не должно иметь расхода на модель."""
    svc, orders, session = service
    asyncio.run(run_demo(svc, orders))
    session.commit()

    from sqlalchemy import select

    from app.infrastructure.database.models import AnalysisModel

    rows = session.execute(select(AnalysisModel)).scalars().all()
    assert len(rows) == 20
    # У гейтованных решений нет токенов: модель не вызывалась.
    for row in rows:
        if row.review_reason and "стоп-слово" in (row.review_reason or ""):
            assert row.tokens_in is None and row.cost_rub is None


def test_intake_fields_are_registered():
    registry = load_registry("incoming-requests")
    names = set(registry.names())
    assert {"client", "channel", "request_type", "urgency", "amount"} <= names
    assert registry.field("client").column == "client_name"
    assert registry.field("request_type").in_attributes


def test_card_endpoint_speaks_the_pack_language(client, sample_payload, app):
    """Карточка отдаётся и в API: тот же текст, что в отчёте, без фрилансерских слов.

    Без этого экран показывал «Откликаться» на заявку компании, а отчёт — «принять в работу»:
    одно и то же решение двумя словарями, и заказчик видит расхождение.
    """
    session = app.state.database.new_session()
    try:
        profiles = ProfileRepository(session)
        profile = profiles.ensure_default()
        profiles.update_profile(
            profile.id, {"preferences": {**(profile.preferences or {}), "pack_id": "incoming-requests"}}
        )
        session.commit()
    finally:
        session.close()

    order_id = client.post(
        "/api/v1/orders",
        json={
            **sample_payload,
            "title": "Счёт на оплату за март",
            "description": "Прошу выставить счёт за март, сумма 48000 рублей, реквизиты прежние.",
            "source": "email",
            "external_id": "card-1",
        },
    ).json()["id"]
    client.post(f"/api/v1/orders/{order_id}/analyze", json={})

    response = client.get(f"/api/v1/orders/{order_id}/card")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pack_id"] == "incoming-requests"
    card = body["card"].lower()
    assert "принять" in card or "человеку" in card
    for word in ("отклик", "ставка", "фриланс"):
        assert word not in card, f"в карточке для заказчика встретилось «{word}»"


def test_card_endpoint_is_explicit_when_there_is_no_decision(client, sample_payload):
    order_id = client.post("/api/v1/orders", json={**sample_payload, "source": "manual"}).json()["id"]
    response = client.get(f"/api/v1/orders/{order_id}/card")
    assert response.status_code == 404
    assert "сначала запустите разбор" in response.json()["detail"]


def test_pack_endpoint_gives_panel_words_for_the_domain(client, app):
    """Панель компании должна называть свои показатели словами пакета.

    Экран держал подписи в коде и писал «фриланс», «отклик», «доля корректных JSON»
    поверх пакета «входящие заявки»: заказчик видел чужой продукт на своём же экране.
    """
    session = app.state.database.new_session()
    try:
        profiles = ProfileRepository(session)
        profile = profiles.ensure_default()
        profiles.update_profile(
            profile.id, {"preferences": {**(profile.preferences or {}), "pack_id": "incoming-requests"}}
        )
        session.commit()
    finally:
        session.close()

    body = client.get("/api/v1/pack").json()
    assert body["id"] == "incoming-requests"
    assert "Входящие заявки" in body["label"]
    assert "фриланс" not in body["subtitle"].lower()
    assert body["kpi"]["recommended"] == "Можно принять"
    assert body["kpi"]["orders"] == "Обращений"
    assert body["words"]["accept"] == "принять в работу"


def test_freelance_pack_keeps_its_own_words(client, app):
    # Профиль общий на модуль: возвращаем пакет явно, иначе тест зависит от порядка.
    session = app.state.database.new_session()
    try:
        profiles = ProfileRepository(session)
        profile = profiles.ensure_default()
        profiles.update_profile(
            profile.id, {"preferences": {**(profile.preferences or {}), "pack_id": "freelance"}}
        )
        session.commit()
    finally:
        session.close()

    body = client.get("/api/v1/pack").json()
    assert body["id"] == "freelance"
    assert body["kpi"]["recommended"] == "Рекомендовано к отклику"
