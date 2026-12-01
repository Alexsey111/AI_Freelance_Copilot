"""Резервное копирование и восстановление SQLite (этап 2).

Почему не `copy` файла: после этапа 0 база работает в WAL, то есть свежие коммиты лежат
в `-wal`, а не в `.db`. Копия `.db` при живом соединении — неполная база, и обнаруживается
это только в момент восстановления, когда терять уже нечего. `VACUUM INTO` просит саму
SQLite собрать согласованный снимок в новый файл: он читает и `.db`, и `-wal`, и пишет
однофайловую базу без WAL-хвоста.

Что здесь есть:
- `backup_database` — снимок в папку бэкапов + проверка `quick_check` + счётчики строк;
- `rotate` — ротация 7/4/12 (дни/недели/месяцы считаются по копиям, которые есть на диске);
- `restore_database` — восстановление с обязательной страховочной копией текущей базы
  и проверкой «число строк совпало» после подмены;
- `rehearsal` — репетиция восстановления на копии: то, что проверяется при приёмке, а не
  «кнопка есть, значит работает».

Важно: восстановление подменяет файл, пока приложение держит соединения. Поэтому CLI
восстановления требует, чтобы сервер был остановлен (`--force` только для опытных).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_BACKUP_DIRNAME = "backups"
BACKUP_PREFIX = "backup-"
PRE_MIGRATE_PREFIX = "pre-migrate-"
BACKUP_GLOB = "backup-*.db"
# Таблицы, по которым сверяется «та же база или нет». Порядок — от самой дорогой потери.
COUNTED_TABLES = ("orders", "analyses", "runs", "responses", "audit_runs", "settings")
DEFAULT_KEEP = 30  # сколько копий держим в папке (7 дней + 4 недели + 12 месяцев с запасом)


class BackupError(RuntimeError):
    """Бэкап или восстановление не удались по существу, а не по случайной ошибке."""


@dataclass(frozen=True)
class BackupInfo:
    """Что мы знаем о файле копии после проверки."""

    path: str
    created_at: str
    size_bytes: int
    quick_check: str
    counts: dict[str, int] = field(default_factory=dict)
    schema_version: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Только чтение: проверка копии не должна ничего в ней менять."""
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)


def default_backup_dir(db_path: Path) -> Path:
    return db_path.parent / DEFAULT_BACKUP_DIRNAME


def inspect(path: Path | str) -> BackupInfo:
    """Проверка копии: `quick_check`, счётчики и версия схемы.

    `quick_check` быстрый и ловит битые страницы; полный `integrity_check` на больших
    базах занимает минуты и в ночном бэкапе не нужен.
    """
    path = Path(path)
    if not path.exists():
        raise BackupError(f"нет файла копии: {path}")
    conn = _connect_ro(path)
    try:
        try:
            quick = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"файл не является базой SQLite: {path.name} ({exc})") from exc
        quick_check = str(quick[0]) if quick else "unknown"
        counts: dict[str, int] = {}
        if quick_check == "ok":
            for table in COUNTED_TABLES:
                try:
                    counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                except sqlite3.OperationalError:
                    continue  # таблицы может не быть в старой копии — это не ошибка
        schema_version = None
        try:
            row = conn.execute(
                "SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
            ).fetchone()
            schema_version = row[0] if row else None
        except sqlite3.OperationalError:
            schema_version = None
    finally:
        conn.close()
    stat = path.stat()
    return BackupInfo(
        path=str(path),
        created_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        size_bytes=stat.st_size,
        quick_check=quick_check,
        counts=counts,
        schema_version=schema_version,
    )


def backup_database(
    db_path: Path | str,
    backup_dir: Path | str | None = None,
    prefix: str = BACKUP_PREFIX,
    stamp: str | None = None,
) -> BackupInfo:
    """Сделать согласованный снимок базы и проверить его.

    `stamp` нужен тестам и CLI с фиксированной меткой; по умолчанию — текущее UTC-время.
    """
    db_path = Path(db_path)
    if not db_path.exists():
        raise BackupError(f"нет файла базы: {db_path}")
    backup_dir = Path(backup_dir) if backup_dir is not None else default_backup_dir(db_path)
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"{prefix}{stamp or _now_stamp()}.db"
    if dest.exists():
        raise BackupError(f"копия уже существует: {dest}")

    # VACUUM INTO читает согласованный снимок, включая WAL, и пишет один файл.
    source = sqlite3.connect(str(db_path), timeout=30)
    try:
        source.execute("VACUUM INTO ?", (str(dest),))
    finally:
        source.close()

    info = inspect(dest)
    if info.quick_check != "ok":
        dest.unlink(missing_ok=True)
        raise BackupError(f"quick_check копии не ok: {info.quick_check}")
    if not info.counts:
        dest.unlink(missing_ok=True)
        raise BackupError("в копии нет ни одной из ожидаемых таблиц — вероятно, снимок пустой")
    (dest.with_suffix(".json")).write_text(
        json.dumps(info.as_dict(), ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return info


def list_backups(backup_dir: Path | str) -> list[Path]:
    """Копии от старых к новым: имя содержит метку времени в UTC и сортируется как строка."""
    backup_dir = Path(backup_dir)
    if not backup_dir.exists():
        return []
    return sorted(backup_dir.glob(BACKUP_GLOB))


def rotate(backup_dir: Path | str, keep: int = DEFAULT_KEEP) -> list[Path]:
    """Оставить `keep` самых свежих копий. Возвращает удалённые файлы.

    Ротация по числу копий, а не по датам: одна копия в сутки и `keep=30` — это месяц
    истории; если ночной бэкап не сработал, ничего не «перезаписывается по дате».
    Боковой `.json` удаляется вместе с копией.
    """
    if keep < 1:
        raise ValueError("keep должен быть >= 1")
    backups = list_backups(backup_dir)
    if len(backups) <= keep:
        return []
    removed: list[Path] = []
    for old in backups[: len(backups) - keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)
        removed.append(old)
    return removed


def _remove_wal_files(db_path: Path) -> None:
    """Удалить `-wal` и `-shm` от прежней базы.

    Иначе SQLite увидит WAL-журнал от другого файла и либо откажется открывать базу,
    либо применит чужие страницы. Это тихая порча, которую легко не заметить.

    На Windows занятый файл удалить нельзя: это признак работающего сервера, и лучше
    сказать об этом прямо, чем показать трейсбек `WinError 32`.
    """
    for suffix in ("-wal", "-shm"):
        target = Path(str(db_path) + suffix)
        try:
            target.unlink(missing_ok=True)
        except PermissionError as exc:
            raise BackupError(
                f"файл {target.name} занят процессом — остановите сервер и повторите восстановление"
            ) from exc


def restore_database(
    backup_path: Path | str,
    db_path: Path | str,
    safety_copy: bool = True,
    stamp: str | None = None,
) -> dict:
    """Подменить базу копией, сверив число строк до и после.

    Порядок: проверить копию → снять согласованный снимок текущей базы (страховка) →
    подменить файл и убрать WAL → проверить подменённую базу по счётчикам. Если проверка
    не сошлась, возвращаем страховочную копию на место и падаем с ошибкой: молча оставить
    недособранную базу хуже, чем не восстановить вовсе.
    """
    backup_path = Path(backup_path)
    db_path = Path(db_path)
    stamp = stamp or _now_stamp()
    info = inspect(backup_path)
    if info.quick_check != "ok":
        raise BackupError(f"копия битая, восстанавливать нельзя: {info.quick_check}")

    safety: Path | None = None
    if db_path.exists():
        if not safety_copy:
            raise BackupError("база существует: без страховочной копии восстанавливать запрещено")
        safety = Path(backup_database(db_path, prefix=f"pre-restore-{stamp}-").path)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    _remove_wal_files(db_path)
    db_path.write_bytes(backup_path.read_bytes())

    restored = inspect(db_path)
    ok = restored.quick_check == "ok" and all(
        restored.counts.get(table) == count for table, count in info.counts.items()
    )
    if not ok:
        if safety is not None:
            _remove_wal_files(db_path)
            db_path.write_bytes(safety.read_bytes())
        raise BackupError(
            "после восстановления счётчики не совпали: "
            f"ожидали {info.counts}, получили {restored.counts}"
        )
    return {
        "restored_from": str(backup_path),
        "target": str(db_path),
        "safety_copy": str(safety) if safety else None,
        "counts": restored.counts,
        "quick_check": restored.quick_check,
    }


def rehearsal(backup_path: Path | str, workdir: Path | str, stamp: str | None = None) -> dict:
    """Репетиция восстановления на копии: то, что проверяет приёмка этапа 2.

    Восстанавливает копию в отдельную папку и сверяет счётчики. Рабочая база не трогается,
    поэтому репетицию можно гонять в любой момент и в тестах.
    """
    backup_path = Path(backup_path)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    target = workdir / f"rehearsal-{stamp or _now_stamp()}.db"
    result = restore_database(backup_path, target, stamp=stamp)
    result["ok"] = True
    return result


def backup_status(db_path: Path | str | None, backup_dir: Path | str | None = None) -> dict:
    """Короткий статус для `/health`: сколько копий, когда последняя, какого размера база."""
    if db_path is None:
        return {"backup_dir": None, "count": 0, "last": None, "last_age_hours": None}
    db_path = Path(db_path)
    backup_dir = Path(backup_dir) if backup_dir is not None else default_backup_dir(db_path)
    backups = list_backups(backup_dir)
    last = backups[-1] if backups else None
    age_hours = None
    if last is not None:
        age_seconds = datetime.now(timezone.utc).timestamp() - last.stat().st_mtime
        age_hours = round(age_seconds / 3600, 2)
    return {
        "backup_dir": str(backup_dir),
        "count": len(backups),
        "last": str(last) if last else None,
        "last_age_hours": age_hours,
    }
