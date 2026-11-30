"""Ключ модели в Windows Credential Manager (пункт 7 этапа 0).

Проверяем не «функция существует», а три вещи: секрет реально сохраняется и читается
средствами Windows, переменная окружения имеет приоритет, и значение ключа не попадает
ни в `health`, ни в вывод CLI.
"""

from __future__ import annotations

import sys
import uuid

import pytest

from app.config import Settings
from app.infrastructure.secrets import (
    CREDENTIAL_TARGET,
    delete_secret,
    llm_api_key_source,
    read_secret,
    resolve_llm_api_key,
    wincred,
    write_secret,
)

WINDOWS = sys.platform == "win32"


def _settings(**overrides) -> Settings:
    base = dict(_env_file=None, app_env="test", database_url="sqlite://", llm_provider="mock")
    base.update(overrides)
    return Settings(**base)


@pytest.mark.skipif(not WINDOWS, reason="Credential Manager есть только на Windows")
def test_secret_roundtrip_through_windows_credential_manager():
    target = f"AIFreelanceCopilot/test-{uuid.uuid4().hex}"
    value = "sk-test-roundtrip-1234567890"
    try:
        assert read_secret(target) is None
        write_secret(value, target=target)
        assert read_secret(target) == value
        assert delete_secret(target) is True
        assert read_secret(target) is None
        assert delete_secret(target) is False  # повторное удаление — не ошибка
    finally:
        delete_secret(target)


def test_env_var_wins_over_credential_manager(monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.secrets.read_secret", lambda target=CREDENTIAL_TARGET: "vault-key"
    )
    settings = _settings(llm_api_key="env-key")

    assert resolve_llm_api_key(settings) == "env-key"
    assert llm_api_key_source(settings) == "env"


def test_credential_manager_used_when_env_is_empty(monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.secrets.read_secret", lambda target=CREDENTIAL_TARGET: "vault-key"
    )
    settings = _settings(llm_api_key=None)

    assert resolve_llm_api_key(settings) == "vault-key"
    assert llm_api_key_source(settings) == "credential_manager"


def test_no_key_anywhere_is_reported_as_none(monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.secrets.read_secret", lambda target=CREDENTIAL_TARGET: None
    )
    settings = _settings(llm_api_key=None)

    assert resolve_llm_api_key(settings) is None
    assert llm_api_key_source(settings) == "none"


def test_provider_factory_takes_key_from_credential_manager(monkeypatch):
    """CLI сохранил ключ — фабрика провайдера берёт его без .env."""
    monkeypatch.setattr(
        "app.infrastructure.secrets.read_secret", lambda target=CREDENTIAL_TARGET: "vault-key"
    )
    from app.infrastructure.llm.factory import build_llm_provider

    settings = _settings(llm_provider="openai", llm_api_key=None)
    provider = build_llm_provider(settings)

    assert provider._client.api_key == "vault-key"


def test_health_reports_source_but_never_the_key(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite://",
        llm_provider="mock",
        llm_api_key="sk-must-not-leak-123456",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/api/v1/health")

    body = response.json()
    assert body["provider"]["api_key_source"] == "env"
    assert "sk-must-not-leak-123456" not in response.text


@pytest.mark.skipif(not WINDOWS, reason="Credential Manager есть только на Windows")
def test_cli_status_prints_length_not_value(capsys):
    target = f"AIFreelanceCopilot/test-{uuid.uuid4().hex}"
    value = "sk-cli-should-stay-hidden-1"
    try:
        write_secret(value, target=target)
        code = wincred.main(["status", "--target", target])
        out = capsys.readouterr().out
        assert code == 0
        assert value not in out
        assert str(len(value)) in out
    finally:
        delete_secret(target)
