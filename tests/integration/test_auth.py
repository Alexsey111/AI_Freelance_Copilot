"""Приёмка этапа 1: доступ, роли, ключ машины, автор в аудите.

Каждый тест отвечает на вопрос, который задаст покупатель или проверяющий:
- без входа API вообще ничего не отдаёт?
- наблюдатель может смотреть, но не менять?
- выключенный сотрудник теряет доступ сразу, а не «когда истечёт токен»?
- агент ходит по ключу, и ключ можно отозвать?
- в аудите видно, кто нажал кнопку?
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.auth_helpers import TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME, create_user, login


def _login(client, username, password):
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    return response


def test_without_token_nothing_is_returned(client):
    """401 на закрытых разделах и 200 на /health — и никаких данных в 401."""
    fresh = TestClient(client.app)
    fresh.__enter__()
    try:
        for path in ("/api/v1/orders", "/api/v1/settings", "/api/v1/audit", "/api/v1/profiles"):
            response = fresh.get(path)
            assert response.status_code == 401, (path, response.text)
            assert response.json()["code"] == "unauthorized"
            assert "items" not in response.json()
        assert fresh.get("/api/v1/health").status_code == 200
        assert fresh.get("/").status_code == 200
    finally:
        fresh.__exit__(None, None, None)


def test_wrong_password_and_unknown_user_answer_the_same(client):
    """Не подсказываем, существует ли пользователь: текст и код одинаковые."""
    wrong = _login(client, TEST_ADMIN_USERNAME, "not-the-password")
    unknown = _login(client, "no-such-user", "not-the-password")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["detail"] == unknown.json()["detail"] == "Неверный логин или пароль"


def test_login_me_logout(client):
    token = login(client)
    me = client.get("/api/v1/auth/me").json()
    assert me["kind"] == "user" and me["role"] == "admin"
    assert me["user"]["username"] == TEST_ADMIN_USERNAME
    assert client.post("/api/v1/auth/logout").status_code == 200
    assert client.get("/api/v1/orders").status_code == 401
    assert token  # токен был выдан и отозван


def test_password_is_not_in_responses_and_stored_hashed(client):
    """Пароль и хеш не утекают; в базе Argon2id, а не открытый текст."""
    body = create_user(client, "hash-check", "viewer", "hash-check-pass-1")
    assert "password" not in body["user"]
    assert body["generated_password"] is None  # пароль задал администратор

    database = client.app.state.database
    with database.session() as session:
        stored = session.connection().exec_driver_sql(
            "SELECT password_hash FROM users WHERE username = 'hash-check'"
        ).scalar_one()
    assert stored.startswith("$argon2id$")
    assert "hash-check-pass-1" not in stored


def test_viewer_reads_but_cannot_change(viewer_client):
    """Наблюдатель: чтение 200, изменение 403, пользователи 403."""
    assert viewer_client.get("/api/v1/orders").status_code == 200
    settings = viewer_client.get("/api/v1/settings")
    assert settings.status_code == 200
    forbidden = viewer_client.put("/api/v1/settings", json={"settings": {}})
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["code"] == "forbidden"
    assert viewer_client.post("/api/v1/orders", json={"title": "x"}).status_code == 403
    assert viewer_client.get("/api/v1/users").status_code == 403


def test_manager_creates_orders_but_not_users(app, client):
    """Менеджер делает работу, но не управляет доступом и не меняет правила."""
    create_user(client, "manager-one", "manager", "manager-pass-123")
    manager = TestClient(app)
    manager.__enter__()
    try:
        login(manager, "manager-one", "manager-pass-123")
        payload = {
            "title": "Разработка Telegram-бота на Python с ИИ",
            "description": "Нужен бот на Python с LLM. Опыт FastAPI, Docker. Срок 3 недели.",
            "source": "manual",
        }
        created = manager.post("/api/v1/orders", json=payload)
        assert created.status_code == 201, created.text
        assert manager.put("/api/v1/settings", json={"settings": {}}).status_code == 403
        assert manager.get("/api/v1/users").status_code == 403
    finally:
        manager.__exit__(None, None, None)


def test_deactivated_user_loses_access_on_next_request(app, client):
    """Деактивация отзывает сессии: старый токен перестаёт работать сразу."""
    created = create_user(client, "soon-gone", "manager", "soon-gone-pass-1")
    user_id = created["user"]["id"]
    worker = TestClient(app)
    worker.__enter__()
    try:
        login(worker, "soon-gone", "soon-gone-pass-1")
        assert worker.get("/api/v1/orders").status_code == 200
        patched = client.patch(f"/api/v1/users/{user_id}", json={"is_active": False})
        assert patched.status_code == 200, patched.text
        assert worker.get("/api/v1/orders").status_code == 401
        assert _login(worker, "soon-gone", "soon-gone-pass-1").status_code == 401
    finally:
        worker.__exit__(None, None, None)


def test_password_reset_revokes_sessions(app, client):
    """Сброс пароля выкидывает старые входы этого человека."""
    created = create_user(client, "reset-me", "manager", "reset-me-pass-1")
    user_id = created["user"]["id"]
    worker = TestClient(app)
    worker.__enter__()
    try:
        login(worker, "reset-me", "reset-me-pass-1")
        reset = client.post(f"/api/v1/users/{user_id}/password", json={})
        assert reset.status_code == 200, reset.text
        issued = reset.json()["generated_password"]
        assert issued and reset.json()["revoked_sessions"] >= 1
        assert worker.get("/api/v1/orders").status_code == 401
        assert _login(worker, "reset-me", issued).status_code == 200
    finally:
        worker.__exit__(None, None, None)


def test_last_admin_cannot_be_switched_off(client):
    """Иначе система останется без управления — это 409, а не тихая потеря доступа."""
    me = client.get("/api/v1/auth/me").json()
    response = client.patch(f"/api/v1/users/{me['user']['id']}", json={"is_active": False})
    assert response.status_code == 409
    demote = client.patch(f"/api/v1/users/{me['user']['id']}", json={"role": "viewer"})
    assert demote.status_code == 409


def test_api_key_works_for_machine_and_can_be_revoked(client):
    """Агент ходит по X-Api-Key; ключ не показывается в списке и отзывается."""
    created = client.post("/api/v1/api-keys", json={"name": "agent-test", "role": "manager"})
    assert created.status_code == 201, created.text
    raw = created.json()["api_key"]
    key_id = created.json()["key"]["id"]
    assert raw and raw not in client.get("/api/v1/api-keys").text

    agent = TestClient(client.app)
    agent.__enter__()
    try:
        assert agent.get("/api/v1/orders").status_code == 401
        assert agent.get("/api/v1/orders", headers={"X-Api-Key": raw}).status_code == 200
        me = agent.get("/api/v1/auth/me", headers={"X-Api-Key": raw}).json()
        assert me["kind"] == "api_key" and me["role"] == "manager"
        # Ключ менеджера не открывает раздел пользователей.
        assert agent.get("/api/v1/users", headers={"X-Api-Key": raw}).status_code == 403
        assert client.delete(f"/api/v1/api-keys/{key_id}").status_code == 200
        assert agent.get("/api/v1/orders", headers={"X-Api-Key": raw}).status_code == 401
    finally:
        agent.__exit__(None, None, None)


def test_audit_records_who_did_it(app, client):
    """В аудите появился автор: id пользователя и его имя."""
    create_user(client, "audited-manager", "manager", "audited-pass-12")
    worker = TestClient(app)
    worker.__enter__()
    try:
        login(worker, "audited-manager", "audited-pass-12")
        created = worker.post(
            "/api/v1/orders",
            json={
                "title": "Разработка Telegram-бота на Python с ИИ",
                "description": "Нужен бот на Python с LLM. Опыт FastAPI, Docker. Срок 3 недели.",
                "source": "manual",
            },
        )
        assert created.status_code == 201, created.text
        rows = client.get("/api/v1/audit", params={"action": "create_order", "page_size": 50}).json()
        mine = [item for item in rows["items"] if item.get("actor") == "audited-manager"]
        assert mine, rows
        assert mine[0]["user_id"] is not None
    finally:
        worker.__exit__(None, None, None)


def test_production_hides_docs_and_openapi():
    """В рабочей установке схемы API нет: это карта системы для атакующего."""
    settings = Settings(
        _env_file=None,
        app_env="production",
        database_url="sqlite://",
        llm_provider="mock",
        auth_bootstrap_password="prod-test-pass-1",
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            # Маршрута нет; middleware закрывает и неизвестные пути — 401 тоже верно.
            assert client.get("/docs").status_code in (401, 404)
            assert client.get("/openapi.json").status_code in (401, 404)
            assert "openapi" not in client.get("/openapi.json").text.lower()
            assert client.get("/").json()["docs"] is None
            assert client.get("/api/v1/orders").status_code == 401
            login(client, TEST_ADMIN_USERNAME, "prod-test-pass-1")
            assert client.get("/api/v1/orders").status_code == 200
    finally:
        app.state.database.dispose()


def test_cors_preflight_needs_no_token(app):
    """Браузер должен получать ответ на OPTIONS без входа, иначе UI не заведётся."""
    with TestClient(app) as client:
        response = client.options(
            "/api/v1/orders",
            headers={
                "Origin": "http://127.0.0.1:8501",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "http://127.0.0.1:8501"


def test_settings_password_is_used_for_bootstrap():
    """Пароль первого администратора берётся из настройки, а не из воздуха."""
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite://",
        llm_provider="mock",
        auth_bootstrap_password="bootstrap-pass-1",
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            assert _login(client, TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD).status_code == 401
            assert _login(client, TEST_ADMIN_USERNAME, "bootstrap-pass-1").status_code == 200
    finally:
        app.state.database.dispose()


def test_bootstrap_does_not_overwrite_password_file_of_another_database(tmp_path, monkeypatch):
    """Пароль первого админа пишется рядом с его базой и не затирает чужой файл.

    Регрессия с живой системы: запуск приложения на временной базе перезаписывал
    `data/first-admin-password.txt`, и владелец оставался без входа — файл больше
    не совпадал с базой.
    """
    from app.domain.services import auth_service

    repo_file = tmp_path / "data" / "first-admin-password.txt"
    repo_file.parent.mkdir(parents=True, exist_ok=True)
    repo_file.write_text("Пользователь: admin\nПароль: ЖИВОЙ-ПАРОЛЬ\n", encoding="utf-8")
    monkeypatch.setattr(auth_service, "FIRST_ADMIN_FILE", repo_file)

    db_path = tmp_path / "tmp" / "scratch.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        llm_provider="mock",
        auth_bootstrap_password="",  # пусто -> пароль генерируется и пишется в файл
    )
    app = create_app(settings)
    try:
        with TestClient(app):
            pass
    finally:
        app.state.database.dispose()

    assert "ЖИВОЙ-ПАРОЛЬ" in repo_file.read_text(encoding="utf-8"), "чужой файл перезаписан"
    next_to_db = db_path.parent / f"{db_path.stem}.first-admin-password.txt"
    assert next_to_db.exists(), "пароль новой базы должен лежать рядом с ней"
