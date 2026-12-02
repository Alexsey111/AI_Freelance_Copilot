"""CLI администратора: завести человека, сбросить пароль, выдать ключ агенту.

Зачем отдельно от API: первый администратор и ключ машины нужны до того, как есть
кого пускать в интерфейс. CLI работает с базой напрямую, поэтому доступ к нему = доступ
к серверу (файл базы), и это нормально для локальной установки.
"""

from __future__ import annotations

import argparse
import getpass

from sqlalchemy.orm import Session

from app.config import get_settings
from app.domain.services.audit_service import AuditService
from app.domain.services.auth_service import AuthError, AuthService
from app.infrastructure.database.database import Database
from app.infrastructure.database.migrate import apply_migrations, sqlite_file_of
from app.infrastructure.database.repositories import (
    AuditRepository,
    AuthRepository,
    UserRepository,
)
from app.infrastructure.security import PasswordTooShort


def _service(database: Database) -> tuple[AuthService, Session]:
    session = database.new_session()
    service = AuthService(
        UserRepository(session),
        AuthRepository(session),
        get_settings(),
        audit=AuditService(AuditRepository(session)),
    )
    return service, session


def _ask_password(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    typed = getpass.getpass("Пароль (Enter — сгенерировать): ").strip()
    return typed or None


def cmd_user_list(_args) -> int:
    settings = get_settings()
    database = Database(settings.database_url)
    try:
        service, session = _service(database)
        users = service.users.list()
        if not users:
            print("Пользователей нет: сервер создаст первого администратора при старте.")
            return 0
        for user in users:
            state = "активен" if user.is_active else "выключен"
            print(f"{user.id:>3}  {user.username:<24} {user.role:<8} {state}")
        session.close()
    finally:
        database.dispose()
    return 0


def cmd_user_create(args) -> int:
    settings = get_settings()
    database = Database(settings.database_url)
    try:
        apply_migrations(database.url)
        service, session = _service(database)
        try:
            user, issued = service.create_user(
                username=args.username,
                role=args.role,
                password=_ask_password(args.password),
                display_name=args.display_name,
            )
        except (AuthError, PasswordTooShort) as exc:
            print(f"Не получилось: {exc}")
            return 2
        session.commit()
        print(f"Создан {user.username} (роль {user.role}).")
        if args.password is None and issued:
            print(f"Пароль: {issued}  (показывается один раз)")
        session.close()
    finally:
        database.dispose()
    return 0


def cmd_user_reset(args) -> int:
    settings = get_settings()
    database = Database(settings.database_url)
    try:
        service, session = _service(database)
        user = service.users.get_by_username(args.username)
        if user is None:
            print(f"Пользователь {args.username!r} не найден")
            return 2
        try:
            _, issued, revoked = service.reset_password(user.id, _ask_password(args.password))
        except (AuthError, PasswordTooShort) as exc:
            print(f"Не получилось: {exc}")
            return 2
        session.commit()
        print(f"Пароль {user.username} изменён, отозвано сессий: {revoked}.")
        if args.password is None:
            print(f"Новый пароль: {issued}  (показывается один раз)")
        session.close()
    finally:
        database.dispose()
    return 0


def cmd_user_deactivate(args) -> int:
    settings = get_settings()
    database = Database(settings.database_url)
    try:
        service, session = _service(database)
        user = service.users.get_by_username(args.username)
        if user is None:
            print(f"Пользователь {args.username!r} не найден")
            return 2
        try:
            service.update_user(user.id, is_active=not args.enable)
        except AuthError as exc:
            print(f"Не получилось: {exc}")
            return 2
        session.commit()
        print(f"{user.username}: {'включён' if args.enable else 'выключен'}")
        session.close()
    finally:
        database.dispose()
    return 0


def cmd_key_create(args) -> int:
    settings = get_settings()
    database = Database(settings.database_url)
    try:
        apply_migrations(database.url)
        service, session = _service(database)
        try:
            record, raw = service.create_api_key(args.name, args.role)
        except AuthError as exc:
            print(f"Не получилось: {exc}")
            return 2
        session.commit()
        print(f"Ключ {record.name!r} (роль {record.role}) создан. Показывается один раз:")
        print(raw)
        print("Положите его в переменную окружения ORDERS_API_KEY (агент) или поле api_key.")
        session.close()
    finally:
        database.dispose()
    return 0


def cmd_key_list(_args) -> int:
    settings = get_settings()
    database = Database(settings.database_url)
    try:
        service, session = _service(database)
        keys = service.sessions.list_api_keys()
        if not keys:
            print("Ключей нет.")
        for key in keys:
            state = "активен" if key.is_active else "отозван"
            print(f"{key.id:>3}  {key.name:<24} {key.role:<8} {state}")
        session.close()
    finally:
        database.dispose()
    return 0


def cmd_key_revoke(args) -> int:
    settings = get_settings()
    database = Database(settings.database_url)
    try:
        service, session = _service(database)
        match = next(
            (key for key in service.sessions.list_api_keys() if key.name == args.name), None
        )
        if match is None:
            print(f"Ключ {args.name!r} не найден")
            return 2
        service.revoke_api_key(match.id)
        session.commit()
        print(f"Ключ {match.name!r} отозван")
        session.close()
    finally:
        database.dispose()
    return 0


def cmd_backup(args) -> int:
    """Снять согласованный снимок базы и проверить его (этап 2)."""
    from pathlib import Path

    from app.infrastructure.database.backup import (
        BackupError,
        backup_database,
        default_backup_dir,
        rotate,
    )

    settings = get_settings()
    db_path = Path(args.db) if args.db else sqlite_file_of(settings.database_url)
    if db_path is None:
        print("database_url не файловая SQLite — бэкап через VACUUM INTO невозможен")
        return 2
    try:
        info = backup_database(db_path, args.out or default_backup_dir(db_path))
    except BackupError as exc:
        print(f"бэкап не сделан: {exc}")
        return 1
    removed = rotate(args.out or default_backup_dir(db_path), keep=args.keep)
    print(f"бэкап: {info.path}")
    print(f"  размер {info.size_bytes} байт, quick_check {info.quick_check}, схема {info.schema_version}")
    print(f"  строк: {info.counts}")
    if removed:
        print(f"  ротация удалила {len(removed)} старых копий")
    return 0


def cmd_backup_verify(args) -> int:
    """Проверить копию и прогнать репетицию восстановления в отдельную папку."""
    from pathlib import Path
    from tempfile import mkdtemp

    from app.infrastructure.database.backup import BackupError, list_backups, rehearsal

    paths = [Path(item) for item in (args.paths or [])]
    if not paths:
        settings = get_settings()
        db_path = sqlite_file_of(settings.database_url)
        if db_path is None:
            print("database_url не файловая SQLite")
            return 2
        paths = list_backups(db_path.parent / "backups")[-args.last :]
    if not paths:
        print("копий нет")
        return 1
    failed = 0
    for path in paths:
        try:
            if args.rehearse:
                result = rehearsal(path, mkdtemp(prefix="restore-check-"))
                print(f"ok   {path.name}: репетиция восстановления, строк {result['counts']}")
            else:
                from app.infrastructure.database.backup import inspect

                info = inspect(path)
                good = info.quick_check == "ok"
                print(f"{'ok  ' if good else 'бито'} {path.name}: {info.quick_check}, строк {info.counts}")
                failed += 0 if good else 1
        except BackupError as exc:
            failed += 1
            print(f"ошибка {path.name}: {exc}")
    return 1 if failed else 0


def cmd_restore(args) -> int:
    """Восстановить базу из копии (сервер должен быть остановлен)."""
    from pathlib import Path

    from app.infrastructure.database.backup import BackupError, restore_database

    settings = get_settings()
    db_path = Path(args.db) if args.db else sqlite_file_of(settings.database_url)
    if db_path is None:
        print("database_url не файловая SQLite")
        return 2
    if not args.yes:
        print("Восстановление подменяет файл базы. Остановите сервер и повторите с --yes.")
        print(f"  копия: {args.source}")
        print(f"  база:  {db_path}")
        return 2
    try:
        result = restore_database(args.source, db_path)
    except BackupError as exc:
        print(f"восстановление не выполнено: {exc}")
        return 1
    print(f"восстановлено из {result['restored_from']}")
    print(f"  строк: {result['counts']}, quick_check {result['quick_check']}")
    print(f"  страховочная копия прежней базы: {result['safety_copy']}")
    return 0


def cmd_audit_purge(args) -> int:
    """Удалить записи журнала старше срока хранения (правило audit_ttl_days)."""
    from datetime import UTC, datetime, timedelta

    from app.domain.rules import RULES
    from app.infrastructure.database.database import Database
    from app.infrastructure.database.repositories.audit_repository import AuditRepository
    from app.infrastructure.database.repositories.settings_repository import SettingsRepository

    settings = get_settings()
    url = settings.database_url
    if args.db:
        from pathlib import Path

        url = f"sqlite:///{Path(args.db).resolve().as_posix()}"
    database = Database(url)
    session = database.new_session()

    try:
        days = args.days
        if days is None:
            resolved = SettingsRepository(session).resolve({}).get("audit_ttl_days")
            rule = RULES["audit_ttl_days"]
            value = rule.coerce(resolved.raw) if resolved and resolved.raw else rule.default
            days = int(value) if isinstance(value, (int, float)) else 90
        days = int(days)
        cutoff = datetime.now(UTC) - timedelta(days=days)
        repository = AuditRepository(session)
        if args.dry_run:
            count = repository.count_older_than(cutoff)
            print(f"будет удалено {count} записей аудита старше {cutoff:%Y-%m-%d %H:%M} UTC")
            print(f"  срок хранения: {days} дней; всего записей: {repository.count_all()}")
            return 0
        removed = repository.purge_older_than(cutoff)
        session.commit()
        print(f"удалено {removed} записей аудита старше {cutoff:%Y-%m-%d %H:%M} UTC")
        print(f"  срок хранения: {days} дней; осталось: {repository.count_all()}")
        return 0
    finally:
        session.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Управление доступом и данными: люди, ключи машин, бэкап (этапы 1–2).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser("backup", help="снять снимок базы (VACUUM INTO)")
    backup.add_argument("--db", default=None, help="файл базы; по умолчанию из настроек")
    backup.add_argument("--out", default=None, help="папка для копий; по умолчанию data/backups")
    backup.add_argument("--keep", type=int, default=30, help="сколько копий держать")
    backup.set_defaults(func=cmd_backup)

    verify = sub.add_parser("backup-verify", help="проверить копии и репетицию восстановления")
    verify.add_argument("paths", nargs="*", help="файлы копий; пусто — последние из папки")
    verify.add_argument("--last", type=int, default=1, help="сколько последних копий проверить")
    verify.add_argument("--rehearse", action="store_true", help="восстановить в отдельную папку")
    verify.set_defaults(func=cmd_backup_verify)

    restore = sub.add_parser("restore", help="восстановить базу из копии")
    restore.add_argument("--from", dest="source", required=True, help="файл копии")
    restore.add_argument("--db", default=None, help="файл базы; по умолчанию из настроек")
    restore.add_argument("--yes", action="store_true", help="подтвердить подмену файла базы")
    restore.set_defaults(func=cmd_restore)

    purge = sub.add_parser("audit-purge", help="удалить старые записи журнала действий")
    purge.add_argument("--db", default=None, help="файл базы; по умолчанию из настроек")
    purge.add_argument("--days", type=int, default=None, help="срок хранения; пусто — из настроек")
    purge.add_argument("--dry-run", action="store_true", help="только показать, что удалится")
    purge.set_defaults(func=cmd_audit_purge)

    user = sub.add_parser("user", help="пользователи")
    user_sub = user.add_subparsers(dest="user_command", required=True)
    user_sub.add_parser("list", help="список").set_defaults(func=cmd_user_list)

    create = user_sub.add_parser("create", help="завести пользователя")
    create.add_argument("--username", required=True)
    create.add_argument("--role", default="viewer", choices=["admin", "manager", "viewer"])
    create.add_argument("--password", default=None, help="не задан — спросим или сгенерируем")
    create.add_argument("--display-name", default="")
    create.set_defaults(func=cmd_user_create)

    reset = user_sub.add_parser("reset", help="сменить пароль")
    reset.add_argument("--username", required=True)
    reset.add_argument("--password", default=None)
    reset.set_defaults(func=cmd_user_reset)

    deactivate = user_sub.add_parser("deactivate", help="выключить или включить")
    deactivate.add_argument("--username", required=True)
    deactivate.add_argument("--enable", action="store_true", help="наоборот, включить")
    deactivate.set_defaults(func=cmd_user_deactivate)

    key = sub.add_parser("api-key", help="ключи машин")
    key_sub = key.add_subparsers(dest="key_command", required=True)
    key_create = key_sub.add_parser("create", help="выдать ключ")
    key_create.add_argument("--name", required=True)
    key_create.add_argument("--role", default="manager", choices=["admin", "manager", "viewer"])
    key_create.set_defaults(func=cmd_key_create)
    key_sub.add_parser("list", help="список").set_defaults(func=cmd_key_list)
    key_revoke = key_sub.add_parser("revoke", help="отозвать")
    key_revoke.add_argument("--name", required=True)
    key_revoke.set_defaults(func=cmd_key_revoke)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
