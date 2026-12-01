"""Миграции при запуске приложения.

Зачем: `create_all()` создаёт отсутствующие таблицы, но не умеет добавлять колонки
в уже существующую базу. Без этого новая версия программы открывала бы старую базу
и падала на первом запросе к новой колонке. Для окна на Windows это недопустимо:
пользователь не обязан помнить про `python -m migrations.apply`.

In-memory база тестов пропускается: файла нет, применять некуда, а схему создаёт
`create_all()`.

Этап 2 добавил два правила:
- **перед применением миграций снимается снимок базы** (`VACUUM INTO`, папка `backups/`):
  миграция — единственная операция, которая меняет схему живой базы, и откатывать её
  нечем, кроме копии; нет снимка — миграцию не запускаем;
- **ошибка миграции не глотается молча**: она сохраняется в статусе и отдаётся в `/health`
  (`migration_error`), иначе сервер поднимается «зелёным» на полумигрированной схеме.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.infrastructure.database.backup import BackupError, backup_database, default_backup_dir

logger = logging.getLogger(__name__)

# Последний результат применения миграций: читается `/health`, пишется при старте и из CLI.
_STATUS: dict = {
    "applied": [],
    "pending_before": [],
    "error": None,
    "snapshot": None,
    "checked_at": None,
}


def sqlite_file_of(url: str) -> Path | None:
    """Путь к файлу базы, если это файловая SQLite. Иначе None."""
    if not url.startswith("sqlite"):
        return None
    raw = url.split("///", 1)[-1]
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        return None
    return Path(raw).expanduser()


def _migration_module():
    """Модуль `migrations.apply` или None, если запуск не из корня проекта."""
    try:
        from migrations import apply as apply_module
    except ImportError:
        return None
    return apply_module


def pending_versions(path: Path) -> list[str]:
    """Неприменённые миграции для файловой базы (база при этом не меняется)."""
    module = _migration_module()
    if module is None:
        return []
    conn = sqlite3.connect(str(path))
    try:
        done = module.applied_versions(conn)
    finally:
        conn.close()
    return [item.stem for item in module.migration_files() if item.stem not in done]


def last_migration_status() -> dict:
    """Статус последней миграции для `/health` (копия: состояние снаружи не меняется)."""
    return dict(_STATUS)


def apply_migrations(url: str, snapshot: bool = True) -> list[str]:
    """Применить недостающие миграции к файловой базе. Ошибку не скрываем, но и не падаем.

    Приложение должно подняться: если миграция не применилась, в лог пишется причина,
    а в `/health` — текст ошибки, чтобы администратор увидел её раньше, чем клиент.
    """
    global _STATUS
    path = sqlite_file_of(url)
    _STATUS = {
        "applied": [],
        "pending_before": [],
        "error": None,
        "snapshot": None,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    if path is None or not path.exists():
        return []
    module = _migration_module()
    if module is None:
        logger.warning("миграции не применены: пакет migrations недоступен")
        _STATUS["error"] = "пакет migrations недоступен"
        return []

    try:
        pending = pending_versions(path)
    except Exception as exc:  # noqa: BLE001 - причину показываем в /health
        logger.error("не удалось прочитать версии схемы: %s", exc)
        _STATUS["error"] = f"не удалось прочитать версии схемы: {exc}"
        return []
    _STATUS["pending_before"] = pending

    if pending and snapshot:
        try:
            info = backup_database(path, default_backup_dir(path), prefix="pre-migrate-")
            _STATUS["snapshot"] = info.path
            logger.info("снимок перед миграцией: %s", info.path)
        except BackupError as exc:
            # Без снимка миграцию живой базы не запускаем: отката нет.
            logger.error("снимок перед миграцией не сделан: %s", exc)
            _STATUS["error"] = f"снимок перед миграцией не сделан: {exc}"
            return []

    try:
        applied = module.apply(path)
    except Exception as exc:  # noqa: BLE001 - сообщение важнее трейсбека в этом месте
        logger.error("миграции не применены: %s", exc)
        _STATUS["error"] = str(exc)
        return []
    _STATUS["applied"] = applied
    if applied:
        logger.info("применены миграции: %s", ", ".join(applied))
    return applied
