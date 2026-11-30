"""Вход в тестах: один администратор из bootstrap-настройки.

Тесты, поднимающие приложение вручную (`TestClient(create_app(...))`), вызывают
`login(client)` перед запросами — иначе они получат 401, и это правильное поведение.
"""

from __future__ import annotations

TEST_ADMIN_USERNAME = "admin"
TEST_ADMIN_PASSWORD = "test-password-123"


def login(
    client,
    username: str = TEST_ADMIN_USERNAME,
    password: str = TEST_ADMIN_PASSWORD,
) -> str:
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    token = response.json()["access_token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    return token


def create_user(client, username: str, role: str, password: str) -> dict:
    """Завести пользователя администратором; возвращает тело ответа с паролем."""
    response = client.post(
        "/api/v1/users",
        json={"username": username, "role": role, "password": password},
    )
    assert response.status_code == 201, response.text
    return response.json()


def client_as(app, username: str, password: str):
    """Отдельный клиент под конкретным пользователем (свой cookie/заголовки)."""
    from fastapi.testclient import TestClient

    test_client = TestClient(app)
    test_client.__enter__()
    login(test_client, username, password)
    return test_client
