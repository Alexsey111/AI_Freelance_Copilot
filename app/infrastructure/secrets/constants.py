"""Имена записей Credential Manager — отдельный модуль без Win32.

Нужен, чтобы пакет `secrets` мог отдать имя записи, не импортируя `wincred`:
иначе `python -m app.infrastructure.secrets.wincred` печатает предупреждение runpy
о модуле, который уже лежит в `sys.modules`.
"""

from __future__ import annotations

CREDENTIAL_TARGET = "AIFreelanceCopilot/llm_api_key"
CREDENTIAL_USERNAME = "llm_api_key"
