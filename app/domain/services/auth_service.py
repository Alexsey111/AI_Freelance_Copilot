"""Вход, роли и ключи машин: что именно разрешено и кому.

Правила, которые здесь держатся (их же проверяют тесты):
- пароль проверяется Argon2id, в базе только хеш; неверный логин и неверный пароль
  отвечают одинаково — не подсказываем, существует ли пользователь;
- деактивированный пользователь теряет доступ на следующем запросе, даже с живым токеном;
- нельзя выключить или разжаловать последнего активного администратора (иначе система
  останется без управления и починить это можно только правкой базы);
- ключ машины показывается один раз, в базе только SHA-256.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.domain.actor import ROLE_LEVELS, Principal, role_at_least
from app.domain.models.api_key import ApiKeyRecord
from app.domain.models.user import User
from app.domain.ports import SettingsLike, default_settings
from app.domain.security import (
    PasswordTooShort,
    generate_password,
    hash_password,
    hash_token,
    needs_rehash,
    new_token,
    verify_password,
)

logger = logging.getLogger(__name__)


class NullAudit:
    """Аудит-заглушка: когда корень сборки не передал настоящий.

    Не молчит совсем: пишет в лог, что событие не попало в журнал базы. Иначе отсутствие
    аудита выглядит как «ничего не происходило».
    """

    def record(self, action: str, **payload) -> None:
        logger.debug("аудит не подключён: %s %s", action, payload)

    def start_timer(self, action: str):  # совместимость с AuditService.start_timer
        logger.debug("аудит не подключён: таймер %s", action)
        return None

# Куда писать пароль первого администратора, если рядом с базой писать нельзя
# (установка без файловой базы). По умолчанию — рядом с базой, см. `_password_file`.
FIRST_ADMIN_FILE = Path("data") / "first-admin-password.txt"


class AuthError(Exception):
    """Базовая ошибка входа/управления доступом."""


class LoginFailed(AuthError):
    """Неверный логин или пароль (ответ не различает причину)."""


class UserConflict(AuthError):
    """Имя пользователя занято."""


class LastAdminError(AuthError):
    """Попытка остаться без администратора."""


class RoleError(AuthError):
    """Неизвестная роль."""


@dataclass(slots=True)
class IssuedToken:
    token: str
    user_id: int
    username: str
    role: str
    expires_at: datetime


def _aware(value: datetime | None) -> datetime | None:
    """SQLite отдаёт даты без зоны: для сравнений считаем их UTC."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class AuthService:
    def __init__(
        self,
        users,
        sessions,
        settings: SettingsLike | None = None,
        audit=None,
    ) -> None:
        self.users = users
        self.sessions = sessions
        self.settings = settings or default_settings()
        # Аудит обязателен для входа/выхода: без него не видно, кто и когда входил.
        # Кто именно пишет аудит, решает корень сборки: домен не знает про репозитории.
        self.audit = audit if audit is not None else NullAudit()

    # --- первый запуск ---
    def bootstrap(self) -> str | None:
        """Создать первого администратора, если пользователей нет.

        Возвращает сгенерированный пароль (только для лога/файла) или None, если
        администратор уже есть или пароль задан настройкой. Пароль никогда не пишется
        в аудит и не попадает в API.
        """
        if self.users.count() > 0:
            return None
        username = (self.settings.auth_bootstrap_username or "admin").strip().lower()
        password = self.settings.auth_bootstrap_password
        generated = None
        if not password:
            generated = generate_password()
            password = generated
        self.users.add(
            username=username,
            password_hash=hash_password(password),
            role="admin",
            display_name="Администратор",
        )
        if generated:
            self._save_generated_password(username, generated)
        logger.warning(
            "создан первый администратор %r%s",
            username,
            f", пароль в {self._password_file()}" if generated else " (пароль из настроек)",
        )
        return generated

    def _password_file(self) -> Path:
        """Файл пароля рядом с той базой, где заведён администратор.

        Раньше путь был жёстко `data/first-admin-password.txt`. Это значило, что запуск
        приложения на тестовой или временной базе затирал пароль живого администратора:
        файл перестаёт совпадать с базой, и владелец остаётся без входа.
        """
        url = str(getattr(self.settings, "database_url", "") or "")
        marker = "sqlite:///"
        if marker in url:
            db_path = Path(url.split(marker, 1)[1])
            if db_path.name and db_path.name != ":memory:":
                return db_path.parent / f"{db_path.stem}.first-admin-password.txt"
        return FIRST_ADMIN_FILE

    def _save_generated_password(self, username: str, password: str) -> None:
        target = self._password_file()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Существующий файл не перезаписываем: в нём может лежать пароль другой базы.
            if target.exists() and target.stat().st_size > 0:
                logger.warning(
                    "файл первого пароля уже есть (%s) — новый не записан, пароль в логе",
                    target,
                )
                return
            target.write_text(
                f"Пользователь: {username}\nПароль: {password}\n"
                "Смените пароль после входа и удалите этот файл.\n",
                encoding="utf-8",
            )
            os.chmod(target, 0o600)
        except OSError:  # не смогли записать — пароль останется только в логе сервера
            logger.warning("не удалось записать файл первого пароля: %s", target)

    # --- вход ---
    def login(self, username: str, password: str) -> IssuedToken:
        user = self.users.get_by_username(username)
        if user is None or not user.is_active or not verify_password(user.password_hash, password):
            raise LoginFailed("Неверный логин или пароль")
        if needs_rehash(user.password_hash):
            self.users.update(user.id, password_hash=hash_password(password))
        token = new_token()
        expires_at = datetime.now(UTC) + timedelta(hours=float(self.settings.auth_session_hours))
        self.sessions.create_session(user.id, hash_token(token), expires_at)
        self.users.touch_login(user.id)
        return IssuedToken(
            token=token,
            user_id=user.id,
            username=user.username,
            role=user.role,
            expires_at=expires_at,
        )

    def logout(self, token: str) -> bool:
        return self.sessions.revoke_session(hash_token(token))

    # --- проверка токенов на каждом запросе ---
    def authenticate_session(self, token: str) -> Principal | None:
        found = self.sessions.find_session(hash_token(token))
        if found is None:
            return None
        user, record = found
        if not user.is_active or record.revoked_at is not None:
            return None
        expires_at = _aware(record.expires_at)
        if expires_at is not None and expires_at <= datetime.now(UTC):
            return None
        return Principal(kind="user", id=user.id, username=user.username, role=user.role)

    def authenticate_api_key(self, raw_key: str) -> Principal | None:
        record = self.sessions.find_api_key(hash_token(raw_key))
        if record is None or not record.is_active:
            return None
        self.sessions.touch_api_key(record.id)
        return Principal(kind="api_key", id=record.id, username=f"key:{record.name}", role=record.role)

    # --- управление людьми ---
    def create_user(
        self,
        *,
        username: str,
        role: str,
        password: str | None = None,
        display_name: str = "",
    ) -> tuple[User, str]:
        """Создать пользователя. Возвращает пользователя и пароль (заданный или выданный)."""
        self._check_role(role)
        username = (username or "").strip().lower()
        if not username or len(username) > 64:
            raise AuthError("Имя пользователя: от 1 до 64 символов")
        if self.users.get_by_username(username) is not None:
            raise UserConflict(f"Пользователь {username!r} уже есть")
        issued = password or generate_password()
        try:
            password_hash = hash_password(issued)
        except PasswordTooShort as exc:
            raise AuthError(str(exc)) from exc
        user = self.users.add(
            username=username, password_hash=password_hash, role=role, display_name=display_name
        )
        return user, issued

    def update_user(
        self,
        user_id: int,
        *,
        role: str | None = None,
        is_active: bool | None = None,
        display_name: str | None = None,
    ) -> User:
        user = self.users.get(user_id)
        if user is None:
            raise AuthError(f"Пользователь #{user_id} не найден")
        self._guard_last_admin(user, role=role, is_active=is_active)
        updated = self.users.update(
            user_id, role=role, is_active=is_active, display_name=display_name
        )
        if updated is None:
            raise AuthError(f"Пользователь #{user_id} не найден")
        if is_active is False:
            # Деактивация — не только флаг: живые сессии отзываем сразу.
            self.sessions.revoke_user_sessions(user_id)
        return updated

    def reset_password(self, user_id: int, password: str | None = None) -> tuple[User, str, int]:
        user = self.users.get(user_id)
        if user is None:
            raise AuthError(f"Пользователь #{user_id} не найден")
        issued = password or generate_password()
        try:
            password_hash = hash_password(issued)
        except PasswordTooShort as exc:
            raise AuthError(str(exc)) from exc
        updated = self.users.update(user_id, password_hash=password_hash)
        if updated is None:
            raise AuthError(f"Пользователь #{user_id} не найден")
        revoked = self.sessions.revoke_user_sessions(user_id)
        return updated, issued, revoked

    # --- ключи машин ---
    def create_api_key(self, name: str, role: str = "manager") -> tuple[ApiKeyRecord, str]:
        self._check_role(role)
        name = (name or "").strip().lower()
        if not name:
            raise AuthError("Имя ключа не может быть пустым")
        existing = {item.name for item in self.sessions.list_api_keys()}
        if name in existing:
            raise UserConflict(f"Ключ {name!r} уже есть")
        raw = new_token()
        record = self.sessions.create_api_key(name, hash_token(raw), role)
        return record, raw

    def revoke_api_key(self, key_id: int) -> ApiKeyRecord:
        record = self.sessions.deactivate_api_key(key_id)
        if record is None:
            raise AuthError(f"Ключ #{key_id} не найден")
        return record

    # --- внутреннее ---
    @staticmethod
    def _check_role(role: str) -> None:
        if role not in ROLE_LEVELS:
            raise RoleError(f"Неизвестная роль: {role!r}. Допустимо: {', '.join(ROLE_LEVELS)}")

    def _guard_last_admin(
        self, user, *, role: str | None, is_active: bool | None
    ) -> None:
        if not role_at_least(user.role, "admin"):
            return
        loses_admin = (is_active is False) or (role is not None and not role_at_least(role, "admin"))
        if not loses_admin:
            return
        others = [
            item
            for item in self.users.list()
            if item.id != user.id and item.is_active and role_at_least(item.role, "admin")
        ]
        if not others:
            raise LastAdminError(
                "Это последний активный администратор: сначала назначьте другого"
            )
