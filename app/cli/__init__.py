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


def cmd_check_sample(args) -> int:
    """Проверка на письмах заказчика: карточки решений по его же обращениям (этап продажи).

    Этим закрывается обещание «пришлите 15-20 писем — покажем, как система их разберёт».
    Путь тот же, что у демо и боевого контура: `run_requests` -> `AnalysisService`.
    """
    import asyncio
    from pathlib import Path

    from app.domain.pack import pack_by_id
    from app.domain.rules_provider import RulesProvider
    from app.domain.sample_check import SampleCheckError, load_letters, render_check, run_check
    from app.domain.services.analysis_service import AnalysisService
    from app.domain.services.audit_service import AuditService
    from app.infrastructure.database.database import Database
    from app.infrastructure.database.migrate import apply_migrations
    from app.infrastructure.database.repositories import (
        AnalysisRepository,
        AuditRepository,
        OrderRepository,
        ProfileRepository,
        RunRepository,
        SettingsRepository,
    )
    from app.infrastructure.llm.factory import build_llm_provider
    from app.infrastructure.llm.mock_adapter import MockProvider

    settings = get_settings()
    db_path = args.db or "data/sample-check.db"
    url = f"sqlite:///{Path(db_path).as_posix()}"
    try:
        letters = load_letters(Path(args.input))
    except SampleCheckError as exc:
        print(f"нечего проверять: {exc}")
        return 2

    database = Database(url)
    database.create_all()
    apply_migrations(url)
    try:
        with database.session() as session:
            orders = OrderRepository(session)
            profiles = ProfileRepository(session)
            profile = profiles.ensure_default()
            rules = RulesProvider(
                repository=SettingsRepository(session),
                settings=settings,
                pack=pack_by_id(args.pack).defaults,
            )
            service = AnalysisService(
                order_repository=orders,
                profile_repository=profiles,
                analysis_repository=AnalysisRepository(session),
                audit_service=AuditService(AuditRepository(session)),
                llm_provider=MockProvider() if args.mock else build_llm_provider(settings),
                settings=settings,
                run_repository=RunRepository(session),
                rules=rules,
            )
            if (profile.preferences or {}).get("pack_id") != args.pack:
                profiles.update_profile(
                    profile.id,
                    {"preferences": {**(profile.preferences or {}), "pack_id": args.pack}},
                )
            checked = asyncio.run(run_check(service, orders, letters, pack_id=args.pack))
            session.commit()
    finally:
        database.dispose()

    report = render_check(checked, pack_id=args.pack)
    print(report)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"\nотчёт: {args.out}")
    return 0


def cmd_alerts(args) -> int:
    """Проверить состояние установки и отправить алерты (этап 6).

    Код возврата: 1 при критичном алерте — планировщик Windows увидит «задание упало»
    и это будет заметно, даже если письмо ушло в спам.
    """
    from pathlib import Path

    from app.domain.alerts import collect, render
    from app.infrastructure.database.database import Database
    from app.infrastructure.health_probe import (
        analysis_pulse,
        disk_free_percent,
        pending_migrations,
        pending_orders,
    )
    from app.infrastructure.mail import MailError, SmtpSender, SmtpSettings

    settings = get_settings()
    db_path = args.db or "data/live.db"
    url = f"sqlite:///{Path(db_path).as_posix()}"
    database = Database(url)
    database.create_all()
    session = database.new_session()
    try:
        pulse = analysis_pulse(session)
        pending = pending_orders(session, sla_hours=args.sla_hours)
    finally:
        session.close()
    database.dispose()

    alerts = collect(
        last_ok_at=pulse.last_ok_at,
        last_error_at=pulse.last_error_at,
        last_error=pulse.last_error,
        pending=pending,
        disk_free_percent=disk_free_percent(Path(db_path).parent if Path(db_path).exists() else "."),
        disk_path=str(Path(db_path).parent),
        migration_pending_versions=pending_migrations(url),
        idle_minutes=args.idle_minutes,
    )
    print(render(alerts))

    if alerts and args.email:
        smtp = SmtpSettings.from_settings(settings)
        if not smtp.configured:
            print("письмо не отправлено: задайте SMTP_HOST, SMTP_USER, SMTP_PASSWORD")
        else:
            text = "\n".join(["Состояние установки требует внимания:", "", render(alerts)])
            try:
                SmtpSender(smtp).send(args.email, "Алерт: входящие заявки", text)
                print(f"алерт отправлен на {args.email}")
            except MailError as exc:
                print(f"письмо не отправлено: {exc}")
    return 1 if any(item.is_critical for item in alerts) else 0


def cmd_report(args) -> int:
    """Отчёт за период: в консоль и, по запросу, письмом руководителю (этап 6)."""
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from app.infrastructure.database.database import Database
    from app.infrastructure.database.repositories.report_repository import (
        ReportRepository,
        render_html,
        render_text,
    )
    from app.infrastructure.mail import MailError, SmtpSender, SmtpSettings

    settings = get_settings()
    db_path = args.db or "data/live.db"
    url = f"sqlite:///{Path(db_path).as_posix()}"
    database = Database(url)
    database.create_all()
    session = database.new_session()
    try:
        until = datetime.now(UTC)
        since = until - timedelta(days=args.days)
        stats = ReportRepository(session).summary(since, until, sla_hours=args.sla_hours)
    finally:
        session.close()
    database.dispose()

    text = render_text(stats)
    print(text)

    if args.send:
        to = args.to or settings.report_to
        if not to:
            print("некуда отправлять: укажите --to или REPORT_TO")
            return 2
        smtp = SmtpSettings.from_settings(settings)
        if not smtp.configured:
            print("письмо не отправлено: задайте SMTP_HOST, SMTP_USER, SMTP_PASSWORD")
            return 2
        try:
            SmtpSender(smtp).send(to, f"Входящие заявки: {since:%d.%m} — {until:%d.%m}", text, render_html(stats))
            print(f"отчёт отправлен на {to}")
        except MailError as exc:
            print(f"письмо не отправлено: {exc}")
            return 2
    return 0


def cmd_email_poll(args) -> int:
    """Забрать новые письма из ящика и превратить их в заявки (этап 5).

    Ящик — условие входа на объекте: заявки приходят на `info@`. Повторный запуск не создаёт
    дублей: ключ заявки — корень ветки, а ответ в ветке дописывает тело к первой заявке.
    """
    import asyncio
    import os
    from pathlib import Path

    from app.domain.ingest import ingest_email
    from app.domain.pack import pack_by_id
    from app.domain.rules_provider import RulesProvider
    from app.domain.services.analysis_service import AnalysisService
    from app.infrastructure.database.database import Database
    from app.infrastructure.database.migrate import apply_migrations
    from app.infrastructure.database.repositories import (
        AnalysisRepository,
        AuditRepository,
        OrderRepository,
        ProfileRepository,
        RunRepository,
        SettingsRepository,
    )
    from app.infrastructure.llm.factory import build_llm_provider
    from app.infrastructure.llm.mock_adapter import MockProvider
    from app.infrastructure.sources.email import EmailError, EmailSource, save_attachments

    settings = get_settings()
    source = EmailSource(
        host=args.host or settings.email_host or os.environ.get("EMAIL_HOST", ""),
        user=args.user or settings.email_user or os.environ.get("EMAIL_USER", ""),
        password=args.password or settings.email_password or os.environ.get("EMAIL_PASSWORD", ""),
        folder=args.folder or settings.email_folder or "INBOX",
    )
    try:
        messages = source.poll(limit=args.limit, mark_seen=not args.keep_unread)
    except EmailError as exc:
        print(f"ящик не ответил: {exc}")
        return 1

    print(f"писем: {len(messages)}")
    if not messages:
        return 0

    db_path = args.db or "data/live.db"
    url = f"sqlite:///{Path(db_path).as_posix()}"
    database = Database(url)
    database.create_all()
    apply_migrations(url)
    created = appended = 0
    try:
        with database.session() as session:
            orders = OrderRepository(session)
            profiles = ProfileRepository(session)
            profile = profiles.ensure_default()
            if (profile.preferences or {}).get("pack_id") != args.pack:
                profiles.update_profile(
                    profile.id,
                    {"preferences": {**(profile.preferences or {}), "pack_id": args.pack}},
                )
            rules = RulesProvider(
                repository=SettingsRepository(session),
                settings=settings,
                pack=pack_by_id(args.pack).defaults,
            )
            service = AnalysisService(
                order_repository=orders,
                profile_repository=profiles,
                analysis_repository=AnalysisRepository(session),
                audit_service=AuditService(AuditRepository(session)),
                llm_provider=MockProvider() if args.mock else build_llm_provider(settings),
                settings=settings,
                run_repository=RunRepository(session),
                rules=rules,
            )
            for message in messages:
                result = ingest_email(
                    orders,
                    message,
                    attachments_dir=Path(args.attachments),
                    save_attachments=save_attachments,
                )
                created += 1 if result.created else 0
                appended += 1 if result.body_appended else 0
                print(
                    f"#{result.order.id} {result.order.title[:50]}: "
                    f"{'новая' if result.created else 'дописано' if result.body_appended else 'уже было'}"
                )
                if args.analyze and result.created:
                    outcome = asyncio.run(service.analyze_order(result.order.id))
                    print(
                        f"   решение: {outcome.result.recommendation.value}"
                        f" — {outcome.result.review_reason or outcome.result.reason or ''}"
                    )
            session.commit()
    finally:
        database.dispose()
    print(f"новых заявок: {created}, дописано в ветки: {appended}")
    return 0


def cmd_telegram_poll(args) -> int:
    """Забрать сообщения из Telegram и превратить их в заявки (этап 4).

    Один проход, без демона: опрос в цикле живёт в сервисе, а не в CLI. Ключ заявки
    `tg-<чат>-<сообщение>`, поэтому повторный запуск не создаёт дублей — это важно, потому
    что сеть любит повторять ответ на `getUpdates`.
    """
    import asyncio
    import os
    from pathlib import Path

    from app.domain.pack import pack_by_id
    from app.domain.rules_provider import RulesProvider
    from app.domain.services.analysis_service import AnalysisService
    from app.domain.services.audit_service import AuditService
    from app.infrastructure.database.database import Database
    from app.infrastructure.database.migrate import apply_migrations
    from app.infrastructure.database.repositories import (
        AnalysisRepository,
        AuditRepository,
        OrderRepository,
        ProfileRepository,
        RunRepository,
        SettingsRepository,
    )
    from app.infrastructure.llm.factory import build_llm_provider
    from app.infrastructure.llm.mock_adapter import MockProvider
    from app.infrastructure.sources.telegram import TelegramError, TelegramSource

    token = args.token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    source = TelegramSource(token)
    try:
        poll = source.poll(offset=args.offset, limit=args.limit)
    except TelegramError as exc:
        print(f"канал не ответил: {exc}")
        return 1

    print(f"апдейтов: {poll.raw_count}, сообщений с текстом: {len(poll.messages)}")
    if not poll.messages:
        print("новых сообщений нет")
        return 0

    settings = get_settings()
    db_path = args.db or "data/live.db"
    url = f"sqlite:///{Path(db_path).as_posix()}"
    database = Database(url)
    database.create_all()
    apply_migrations(url)
    created = 0
    try:
        with database.session() as session:
            orders = OrderRepository(session)
            profiles = ProfileRepository(session)
            profile = profiles.ensure_default()
            # Пакет задаётся профилем: иначе разбор пойдёт по фриланс-правилам, и заявка
            # из Telegram получит причину «не указан бюджет» вместо решения по обращению.
            if (profile.preferences or {}).get("pack_id") != args.pack:
                preferences = {**(profile.preferences or {}), "pack_id": args.pack}
                profiles.update_profile(profile.id, {"preferences": preferences})
            rules = RulesProvider(
                repository=SettingsRepository(session),
                settings=settings,
                pack=pack_by_id(args.pack).defaults,
            )
            service = AnalysisService(
                order_repository=orders,
                profile_repository=profiles,
                analysis_repository=AnalysisRepository(session),
                audit_service=AuditService(AuditRepository(session)),
                llm_provider=MockProvider() if args.mock else build_llm_provider(settings),
                settings=settings,
                run_repository=RunRepository(session),
                rules=rules,
            )
            for order in source.to_orders(poll):
                stored, is_new = orders.add_idempotent(order)
                created += 1 if is_new else 0
                if args.analyze:
                    outcome = asyncio.run(service.analyze_order(stored.id))
                    print(
                        f"#{stored.id} {stored.title[:50]}: "
                        f"{outcome.result.recommendation.value}"
                        f" — {outcome.result.review_reason or outcome.result.reason or ''}"
                    )
                else:
                    print(f"#{stored.id} {stored.title[:60]} (импорт)")
            session.commit()
    finally:
        database.dispose()
    print(f"новых заявок: {created}, следующий offset: {poll.next_offset}")
    return 0


def cmd_demo_incoming(args) -> int:
    """Демо пакета «входящие заявки» на 20 обращениях (этап 4).

    Заказчику не показывают слайд: показывают его собственные обращения, разобранные
    и разложенные в карточки. Печатается сводка решений и сами карточки; файл — если просили.
    """
    import asyncio
    from pathlib import Path

    from app.domain.demo_incoming import render_report, run_demo, summary
    from app.domain.pack import pack_by_id
    from app.domain.rules_provider import RulesProvider
    from app.domain.services.analysis_service import AnalysisService
    from app.domain.services.audit_service import AuditService
    from app.infrastructure.database.database import Database
    from app.infrastructure.database.migrate import apply_migrations
    from app.infrastructure.database.repositories import (
        AnalysisRepository,
        AuditRepository,
        OrderRepository,
        ProfileRepository,
        RunRepository,
        SettingsRepository,
    )
    from app.infrastructure.llm.mock_adapter import MockProvider

    settings = get_settings()
    db_path = args.db or "data/demo-incoming.db"
    url = f"sqlite:///{Path(db_path).as_posix()}"
    database = Database(url)
    # Сначала таблицы, потом миграции: миграция добавляет колонки к существующим таблицам,
    # а на пустом файле добавлять некуда.
    database.create_all()
    apply_migrations(url)
    try:
        with database.session() as session:
            orders = OrderRepository(session)
            profiles = ProfileRepository(session)
            profile = profiles.ensure_default()
            # Пакет задаётся профилем: иначе разбор пойдёт по фриланс-правилам, и заявка
            # из Telegram получит причину «не указан бюджет» вместо решения по обращению.
            if (profile.preferences or {}).get("pack_id") != "incoming-requests":
                preferences = {**(profile.preferences or {}), "pack_id": "incoming-requests"}
                profiles.update_profile(profile.id, {"preferences": preferences})
            rules = RulesProvider(
                repository=SettingsRepository(session),
                settings=settings,
                pack=pack_by_id("incoming-requests").defaults,
            )
            service = AnalysisService(
                order_repository=orders,
                profile_repository=profiles,
                analysis_repository=AnalysisRepository(session),
                audit_service=AuditService(AuditRepository(session)),
                llm_provider=MockProvider(),
                settings=settings,
                run_repository=RunRepository(session),
                rules=rules,
            )
            results = asyncio.run(run_demo(service, orders, path=Path(args.requests) if args.requests else None))
            report = render_report(results)
            session.commit()
    finally:
        database.dispose()

    data = summary(results)
    print(f"обращений: {data['total']}, решения: {data['by_decision']}")
    forbidden = data["forbidden_words"]
    print("чужие слова в карточках: " + (", ".join(forbidden) if forbidden else "нет"))
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"отчёт: {args.out}")
    else:
        print()
        print(report)
    return 0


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

    demo = sub.add_parser(
        "demo-incoming",
        help="демо пакета «входящие заявки» на 20 обращениях (mock-модель)",
    )
    demo.add_argument("--db", default=None, help="файл базы; по умолчанию data/demo-incoming.db")
    demo.add_argument("--requests", default=None, help="свой JSON с обращениями")
    demo.add_argument("--out", default=None, help="куда сохранить отчёт (по умолчанию — в терминал)")
    demo.set_defaults(func=cmd_demo_incoming)

    tg = sub.add_parser("telegram-poll", help="забрать сообщения из Telegram в заявки")
    tg.add_argument("--token", default=None, help="токен бота; иначе TELEGRAM_BOT_TOKEN")
    tg.add_argument("--db", default=None, help="файл базы; по умолчанию data/live.db")
    tg.add_argument("--offset", type=int, default=None, help="с какого апдейта читать")
    tg.add_argument("--limit", type=int, default=50, help="сколько апдейтов за раз")
    tg.add_argument("--pack", default="incoming-requests", help="пакет правил")
    tg.add_argument("--analyze", action="store_true", help="сразу разобрать новые заявки")
    tg.add_argument("--mock", action="store_true", help="mock-модель (проверка канала без трат)")
    tg.set_defaults(func=cmd_telegram_poll)

    mail = sub.add_parser("email-poll", help="забрать письма из ящика в заявки")
    mail.add_argument("--host", default=None, help="IMAP-хост; иначе EMAIL_HOST")
    mail.add_argument("--user", default=None, help="логин; иначе EMAIL_USER")
    mail.add_argument("--password", default=None, help="пароль приложения; иначе EMAIL_PASSWORD")
    mail.add_argument("--folder", default=None, help="папка; по умолчанию INBOX")
    mail.add_argument("--db", default=None, help="файл базы; по умолчанию data/live.db")
    mail.add_argument("--pack", default="incoming-requests", help="пакет правил")
    mail.add_argument("--limit", type=int, default=20, help="сколько писем за раз")
    mail.add_argument("--attachments", default="data/attachments", help="куда сохранять вложения")
    mail.add_argument("--keep-unread", action="store_true", help="не помечать письма прочитанными")
    mail.add_argument("--analyze", action="store_true", help="сразу разобрать новые заявки")
    mail.add_argument("--mock", action="store_true", help="mock-модель (проверка канала без трат)")
    mail.set_defaults(func=cmd_email_poll)

    check = sub.add_parser("check-sample", help="проверить на письмах заказчика (папка .eml или .json)")
    check.add_argument("--input", required=True, help="каталог с .eml | файл .json | файл .jsonl")
    check.add_argument("--db", default=None, help="база для прогона; по умолчанию data/sample-check.db")
    check.add_argument("--pack", default="incoming-requests", help="пакет правил")
    check.add_argument("--out", default=None, help="куда записать отчёт (.md или .txt)")
    check.add_argument("--mock", action="store_true", help="mock-модель: проверить контур без трат")
    check.set_defaults(func=cmd_check_sample)

    alerts = sub.add_parser("alerts", help="проверить состояние установки и отправить алерты")
    alerts.add_argument("--db", default=None, help="файл базы; по умолчанию data/live.db")
    alerts.add_argument("--sla-hours", type=int, default=4, help="через сколько часов заявка считается ждущей")
    alerts.add_argument("--idle-minutes", type=int, default=30, help="сколько минут тишины считать простоем")
    alerts.add_argument("--email", default=None, help="кому отправить алерт (по умолчанию только в консоль)")
    alerts.set_defaults(func=cmd_alerts)

    report = sub.add_parser("report", help="отчёт за период; --send отправит письмом")
    report.add_argument("--db", default=None, help="файл базы; по умолчанию data/live.db")
    report.add_argument("--days", type=int, default=7, help="за сколько дней")
    report.add_argument("--sla-hours", type=int, default=4, help="SLA для подсчёта потерянных")
    report.add_argument("--to", default=None, help="адрес получателя; иначе REPORT_TO")
    report.add_argument("--send", action="store_true", help="отправить письмом")
    report.set_defaults(func=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
