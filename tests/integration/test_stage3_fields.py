"""Приёмка реестра полей заявки (этап 3, пункт 3).

Главное утверждение: список полей в `packs/freelance/pack.json` совпадает со схемой базы,
а поле, которого нет в реестре, в систему не попадает. До реестра «поле» жило в восьми
местах, и паритет держался на памяти разработчика: добавили колонку — забыли форму,
добавили поле в форму — забыли маппер.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.field_registry import (
    FIELD_TYPES,
    PACKS_DIR,
    RegistryError,
    load_registry,
    validate_attributes,
)
from app.infrastructure.database.models import OrderModel
from app.main import create_app
from tests.auth_helpers import login

# Колонки, которые принадлежат механике, а не предметной области заявки: их в реестре
# полей нет и быть не должно.
SERVICE_COLUMNS = {
    "id",
    "status",
    "needs_review",
    "raw_input",
    "attributes",
    "created_at",
    "updated_at",
    "queued_at",
    "analysis_attempts",
}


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
        "description": "Нужен бот на Python с LLM. Бюджет 60 000 ₽, срок 3 недели, нужен план.",
        "budget_min": 60000,
        "budget_max": 90000,
        "source": "flru",
        "external_id": "fields-001",
    }
    data.update(extra)
    return data


def test_registry_file_exists_and_parses():
    registry = load_registry("freelance")
    assert registry.pack_id == "freelance"
    assert registry.fields, "реестр пустой — тогда он ничего не проверяет"
    assert all(spec.type in FIELD_TYPES for spec in registry.fields)


def test_every_registry_field_has_a_home():
    """Поле либо колонка модели заявки, либо место в attributes — третьего не дано."""
    registry = load_registry("freelance")
    columns = {column.name for column in OrderModel.__table__.columns}
    for spec in registry.fields:
        if spec.column is None:
            assert spec.in_attributes, f"{spec.name}: поле без колонки должно жить в attributes"
        else:
            assert spec.column in columns, (
                f"поле «{spec.name}» ссылается на колонку «{spec.column}», которой нет в модели"
            )


def test_every_business_column_is_in_the_registry():
    """Обратная сторона паритета: колонка заявки без описания — забытое поле."""
    registry = load_registry("freelance")
    described = {spec.column for spec in registry.column_fields()}
    columns = {column.name for column in OrderModel.__table__.columns}
    missing = columns - described - SERVICE_COLUMNS
    assert not missing, f"колонки без реестра: {sorted(missing)}"


def test_attribute_keys_are_unique_and_named():
    registry = load_registry("freelance")
    names = registry.names()
    assert len(names) == len(set(names))
    assert all(name == name.strip() and name.isascii() for name in names)


def test_unknown_attribute_is_rejected_with_a_hint():
    registry = load_registry("freelance")
    with pytest.raises(ValueError) as exc:
        validate_attributes(registry, {"budget": 50000})
    message = str(exc.value)
    assert "неизвестные поля: budget" in message
    assert "payment_terms" in message, "отказ должен перечислять допустимые ключи"


def test_column_field_cannot_be_smuggled_through_attributes():
    registry = load_registry("freelance")
    with pytest.raises(ValueError) as exc:
        validate_attributes(registry, {"title": "другое название"})
    assert "не для attributes" in str(exc.value)


def test_broken_registry_is_an_error_not_an_empty_list(tmp_path, monkeypatch):
    import app.domain.field_registry as module

    broken = tmp_path / "packs" / "freelance"
    broken.mkdir(parents=True)
    (broken / "pack.json").write_text("{ не json", encoding="utf-8")
    monkeypatch.setattr(module, "PACKS_DIR", tmp_path / "packs")
    module.load_registry.cache_clear()
    try:
        with pytest.raises(RegistryError):
            module.load_registry("freelance")
    finally:
        module.load_registry.cache_clear()


def test_attribute_round_trip_through_api(tmp_path):
    """Дополнительное поле сохраняется, возвращается и не мешает остальному."""
    app = create_app(_settings(tmp_path / "attrs.db"))
    with TestClient(app) as client:
        login(client)
        created = client.post(
            "/api/v1/orders",
            json=_payload(attributes={"payment_terms": "постоплата 50/50", "contact": "@ivan"}),
        )
        assert created.status_code == 201, created.text
        order_id = created.json()["id"]
        detail = client.get(f"/api/v1/orders/{order_id}").json()

    assert detail["attributes"]["payment_terms"] == "постоплата 50/50"
    assert detail["attributes"]["contact"] == "@ivan"
    assert detail["title"].startswith("Разработка")


def test_unknown_attribute_is_422_on_create(tmp_path):
    app = create_app(_settings(tmp_path / "bad-attr.db"))
    with TestClient(app) as client:
        login(client)
        response = client.post("/api/v1/orders", json=_payload(attributes={"срочность": "высокая"}))

    assert response.status_code == 422
    assert "неизвестные поля" in response.json()["detail"]


def test_pack_rules_all_exist_in_registry():
    """Пакет не может ссылаться на правило, которого нет в движке."""
    from app.domain.rules import RULES

    registry = load_registry("freelance")
    unknown = [key for key in registry.rules if key not in RULES]
    assert not unknown, f"пакет ссылается на неизвестные правила: {unknown}"


def test_packs_dir_is_wired_to_the_project():
    assert (PACKS_DIR / "freelance" / "pack.json").exists()
