"""Панель берёт подписи из активного пакета правил.

После разделения репозиториев остался один пакет — фриланс. Проверка держит два
свойства: панель называет показатели словами пакета и неизвестный `pack_id` не
ломает экран, а откатывается на пакет по умолчанию.
"""

from __future__ import annotations

from app.domain.pack import DEFAULT_PACK, pack_by_id
from app.infrastructure.database.repositories.profile_repository import ProfileRepository


def test_panel_speaks_the_words_of_the_active_pack(client, app):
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
    assert body["words"]["apply"] == "откликаться"


def test_unknown_pack_falls_back_to_the_default(client, app):
    session = app.state.database.new_session()
    try:
        profiles = ProfileRepository(session)
        profile = profiles.ensure_default()
        profiles.update_profile(
            profile.id, {"preferences": {**(profile.preferences or {}), "pack_id": "нет-такого"}}
        )
        session.commit()
    finally:
        session.close()

    body = client.get("/api/v1/pack").json()
    assert body["id"] == DEFAULT_PACK.id
    assert pack_by_id("нет-такого") is DEFAULT_PACK


def test_panel_requires_login(app):
    from fastapi.testclient import TestClient

    with TestClient(app) as anonymous:
        assert anonymous.get("/api/v1/pack").status_code in (401, 403)
