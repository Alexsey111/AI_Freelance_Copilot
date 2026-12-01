"""Приёмка этапа 2: бэкап, восстановление, репетиция, версия схемы в /health.

Проверяем не «функция вызвалась», а то, что записано в плане продукта как приёмка:
- база восстановлена из копии, число заявок совпало;
- копия снимается согласованно при живом WAL (копирование файла .db этого не даёт);
- битую копию восстанавливать нельзя;
- при неудачной подмене база возвращается в прежнее состояние;
- /health отдаёт версию схемы, размер базы и статус бэкапа.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.infrastructure.database.backup import (
    BackupError,
    backup_database,
    backup_status,
    inspect,
    list_backups,
    rehearsal,
    restore_database,
    rotate,
)
from app.infrastructure.database.database import Database


def _file_db(tmp_path: Path, name: str = "live.db") -> Path:
    """Файловая база со схемой: in-memory для бэкапа не годится, файла нет."""
    path = tmp_path / name
    database = Database(f"sqlite:///{path.as_posix()}")
    database.create_all()
    database.dispose()
    return path


def _seed_orders(path: Path, count: int, keep_open: bool = False):
    """Пишем заявки напрямую, чтобы не поднимать приложение ради счётчиков.

    `keep_open=True` оставляет соединение открытым: только тогда свежие коммиты лежат
    в `-wal`, а не перенесены в `.db` — именно это состояние и проверяет первый тест.
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        table = [
            (row[1], row[2], row[3], row[4]) for row in conn.execute("PRAGMA table_info(orders)")
        ]
        for index in range(count):
            values: dict[str, object] = {}
            for name, col_type, notnull, default in table:
                if name == "id":
                    continue
                if name == "external_id":
                    values[name] = f"ext-{uuid4().hex[:10]}"
                elif name in {"title", "description"}:
                    values[name] = f"Заявка {index}"
                elif default is not None:
                    continue  # значение подставит сама SQLite
                elif not notnull:
                    continue
                else:
                    values[name] = _filler(col_type, index)
            names = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            conn.execute(f"INSERT INTO orders ({names}) VALUES ({marks})", tuple(values.values()))
        conn.commit()
    finally:
        if not keep_open:
            conn.close()
    return conn if keep_open else None


def _count(path: Path, table: str = "orders") -> int:
    """Число строк в таблице с закрытием соединения: на Windows открытый коннект
    держит `-wal` и мешает восстановлению."""
    conn = sqlite3.connect(str(path))
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def _filler(col_type: str, index: int) -> object:
    """Значение для NOT NULL-колонки без умолчания: тип важнее смысла."""
    upper = (col_type or "").upper()
    if "INT" in upper or "BOOL" in upper:
        return 0
    if any(part in upper for part in ("REAL", "FLOAT", "NUMERIC", "DECIMAL")):
        return 0.0
    if "DATE" in upper or "TIME" in upper:
        return "2026-12-01 10:00:00"
    return f"value-{index}"


def test_backup_includes_wal_tail_that_plain_copy_loses(tmp_path):
    """Ключевая проверка этапа 2: копия .db при живом WAL неполна, VACUUM INTO — полон."""
    path = _file_db(tmp_path)
    live = _seed_orders(path, 5, keep_open=True)
    try:
        wal = Path(str(path) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0, "WAL должен быть непустым для этой проверки"

        naive = tmp_path / "naive-copy.db"
        naive.write_bytes(path.read_bytes())
        naive_count = (
            sqlite3.connect(str(naive)).execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            if _has_orders(naive)
            else 0
        )

        info = backup_database(path, tmp_path / "backups")

        assert info.quick_check == "ok"
        assert info.counts["orders"] == 5, f"в копии {info.counts['orders']} заявок вместо 5"
        assert naive_count < 5, "ожидали, что наивная копия файла потеряет заявки из WAL"
    finally:
        live.close()


def _has_orders(path: Path) -> bool:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='orders'"
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def test_backup_writes_sidecar_and_refuses_missing_db(tmp_path):
    path = _file_db(tmp_path)
    _seed_orders(path, 2)
    info = backup_database(path, tmp_path / "backups", stamp="20261201-120000")
    stored = Path(info.path)
    assert stored.exists()
    sidecar = stored.with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8"))["counts"]["orders"] == 2

    with pytest.raises(BackupError):
        backup_database(tmp_path / "nope.db", tmp_path / "backups")
    with pytest.raises(BackupError):  # вторая копия с той же меткой не перезаписывает первую
        backup_database(path, tmp_path / "backups", stamp="20261201-120000")


def test_rotation_keeps_requested_number_of_copies(tmp_path):
    path = _file_db(tmp_path)
    _seed_orders(path, 1)
    for index in range(5):
        backup_database(path, tmp_path / "backups", stamp=f"2026120{index}-120000")
    assert len(list_backups(tmp_path / "backups")) == 5

    removed = rotate(tmp_path / "backups", keep=2)
    kept = list_backups(tmp_path / "backups")
    assert len(kept) == 2
    assert len(removed) == 3
    assert [item.name for item in kept] == ["backup-20261203-120000.db", "backup-20261204-120000.db"]
    assert kept[0].with_suffix(".json").exists() is not False  # боковой файл остался у живой копии


def test_rehearsal_restores_into_separate_folder(tmp_path):
    """Репетиция: восстановление на копии, рабочая база не тронута."""
    path = _file_db(tmp_path)
    _seed_orders(path, 7)
    info = backup_database(path, tmp_path / "backups")

    result = rehearsal(info.path, tmp_path / "scratch")

    assert result["ok"] is True
    assert result["counts"]["orders"] == 7
    assert Path(result["target"]).exists()
    # рабочая база на месте и не подменялась
    assert sqlite3.connect(str(path)).execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 7


def test_restore_replaces_db_and_keeps_safety_copy(tmp_path):
    path = _file_db(tmp_path)
    _seed_orders(path, 3)
    info = backup_database(path, tmp_path / "backups")

    _seed_orders(path, 4)  # «после копии» появились ещё заявки
    assert _count(path) == 7

    result = restore_database(info.path, path, stamp="20261201-130000")

    assert _count(path) == 3, "восстановление должно вернуть состояние на момент копии"
    assert result["counts"]["orders"] == 3
    safety = Path(result["safety_copy"])
    assert safety.exists()
    # страховочная копия содержит то, что было до восстановления
    assert inspect(safety).counts["orders"] == 7
    # WAL от прежней базы удалён: иначе SQLite применил бы чужие страницы
    assert not Path(str(path) + "-wal").exists()


def test_restore_refuses_corrupted_backup(tmp_path):
    path = _file_db(tmp_path)
    _seed_orders(path, 2)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database at all")

    with pytest.raises(BackupError):
        restore_database(broken, path)
    assert sqlite3.connect(str(path)).execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2


def test_restore_rolls_back_when_counts_do_not_match(tmp_path, monkeypatch):
    """Если после подмены счётчики не сошлись, возвращаем страховочную копию."""
    path = _file_db(tmp_path)
    _seed_orders(path, 3)
    info = backup_database(path, tmp_path / "backups")

    real_inspect = inspect

    def fake_inspect(target):
        result = real_inspect(target)
        if str(target) == str(path) and result.counts.get("orders") == 3:
            # имитируем «копия восстановилась не полностью»
            return type(result)(
                path=result.path,
                created_at=result.created_at,
                size_bytes=result.size_bytes,
                quick_check=result.quick_check,
                counts={**result.counts, "orders": 0},
                schema_version=result.schema_version,
            )
        return result

    monkeypatch.setattr("app.infrastructure.database.backup.inspect", fake_inspect)
    with pytest.raises(BackupError):
        restore_database(info.path, path, stamp="20261201-140000")

    monkeypatch.undo()
    assert sqlite3.connect(str(path)).execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 3


def test_backup_status_reports_age_and_count(tmp_path):
    path = _file_db(tmp_path)
    _seed_orders(path, 1)
    assert backup_status(path)["count"] == 0
    backup_database(path, tmp_path / "backups")
    status = backup_status(path)
    assert status["count"] == 1
    assert status["last_age_hours"] is not None and status["last_age_hours"] >= 0


def test_health_reports_schema_version_and_backup_fields(tmp_path):
    """/health отдаёт состояние данных, а не только «ok»."""
    database_url = f"sqlite:///{(tmp_path / 'live.db').as_posix()}"
    from app.config import Settings
    from app.main import create_app

    application = create_app(
        Settings(_env_file=None, app_env="test", database_url=database_url, llm_provider="mock")
    )
    try:
        with TestClient(application) as client:
            client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "test-password-123"},
            )
            response = client.get("/api/v1/health")
            body = response.json()
        assert response.status_code == 200
        assert body["schema_version"], "версия схемы должна быть видна"
        assert body["migration_error"] is None
        assert body["database_size_bytes"] > 0
        assert body["disk_free_bytes"] > 0
        assert body["backup_count"] == 0
        assert body["last_backup_at"] is None
    finally:
        application.state.database.dispose()


def test_migrations_take_snapshot_on_live_db(tmp_path):
    """Перед миграцией живой базы снимается копия; повторный запуск ничего не делает."""
    from app.infrastructure.database.migrate import apply_migrations, last_migration_status

    path = _file_db(tmp_path)
    _seed_orders(path, 1)
    # Удаляем отметки о миграциях: имитируем базу, которую создал create_all на старой версии.
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("DROP TABLE IF EXISTS schema_version")
        conn.commit()
    finally:
        conn.close()

    applied = apply_migrations(f"sqlite:///{path.as_posix()}")
    status = last_migration_status()

    assert applied, "на базе без schema_version должны примениться миграции"
    assert status["snapshot"], "снимок перед миграцией обязателен"
    assert Path(status["snapshot"]).exists()
    assert status["error"] is None

    again = apply_migrations(f"sqlite:///{path.as_posix()}")
    assert again == []
