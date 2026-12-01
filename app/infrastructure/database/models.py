"""ORM-модели (4 доменные таблицы + таблица аудита) --- ТЗ §5---§8.

Единственное место, где описано физическое хранение. Доменные модели
(app/domain/models) от него не зависят.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.database import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class OrderModel(Base):
    """orders --- основная сущность (ТЗ §5.1)."""

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    budget_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    budget_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="RUB", nullable=False)
    url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="new", nullable=False)
    # Денормализованный флаг последнего анализа: нужен для фильтра ?needs_review=true
    # и экрана "Требуют проверки". Держится в синхроне с status == "needs_review".
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    raw_input: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Поля пакета, у которых нет своей колонки (миграция 0016): список допустимых ключей
    # лежит в packs/<пакет>/pack.json, проверяется на входе.
    attributes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Когда заказ опубликован на площадке (миграция 0002). NULL — неизвестно.
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # Когда решение ушло человеку. NULL — не в очереди (миграция 0002).
    queued_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # Конкуренция по карточке заказа (миграция 0004). NULL — данных нет, это не ноль.
    views: Mapped[int | None] = mapped_column(Integer, nullable=True)
    responses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Наша оценка трудозатрат в часах (миграция 0005). NULL — не оценено.
    estimated_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Окно набора заказов (миграция 0006): когда взяли в работу и когда сдать.
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # Сколько раз запускали разбор (миграция 0012). 0 — не разбирали.
    analysis_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    analyses: Mapped[list[AnalysisModel]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="AnalysisModel.id"
    )

    __table_args__ = (
        # Бизнес-ключ заявки: повтор из того же источника не создаёт вторую строку.
        # NULL в SQLite — разные значения, поэтому ручные заявки не схлопываются.
        Index("ux_orders_source_external", "source", "external_id", unique=True),
        Index("ix_orders_status", "status"),
        Index("ix_orders_needs_review", "needs_review"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<OrderModel id={self.id} status={self.status!r} title={self.title!r}>"


class ProfileModel(Base):
    """profiles --- профиль исполнителя (ТЗ §6). На MVP один активный профиль."""

    __tablename__ = "profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    skills: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    experience: Mapped[str] = mapped_column(Text, default="", nullable=False)
    portfolio: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    preferences: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<ProfileModel id={self.id} name={self.name!r}>"


class UserModel(Base):
    """users — люди, которые работают в системе (миграция 0013).

    Роль определяет, что человеку можно: viewer читает, manager принимает решения,
    admin управляет пользователями, ключами и правилами. Пароль — только Argon2id.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), default="viewer", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<UserModel id={self.id} username={self.username!r} role={self.role!r}>"


class AuthSessionModel(Base):
    """auth_sessions — вход по логину и паролю (миграция 0013).

    Хранится только SHA-256 токена: по базе нельзя войти. Отзыв сессии — `revoked_at`,
    деактивация пользователя проверяется на каждом запросе.
    """

    __tablename__ = "auth_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<AuthSessionModel id={self.id} user_id={self.user_id}>"


class ApiKeyModel(Base):
    """api_keys — доступ машина-машина: агент, n8n, окно (миграция 0013).

    Ключ показывается один раз при создании; в базе — SHA-256. Роль ограничивает,
    что может делать агент: обычно manager (разбирать, отвечать), не admin.
    """

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    role: Mapped[str] = mapped_column(String(16), default="manager", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<ApiKeyModel id={self.id} name={self.name!r} active={self.is_active}>"


class AnalysisModel(Base):
    """analyses --- результат ИИ-анализа заказа (ТЗ §7)."""

    __tablename__ = "analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[int] = mapped_column(ForeignKey("profiles.id"), nullable=False)

    match_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    recommendation: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    matched_skills: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    missing_skills: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    draft_reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Человеческое решение по записи, попавшей в ручную проверку (ТЗ §25)
    review_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    raw_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Расход вызова, из которого получено решение (миграция 0014). NULL — неизвестно
    # (запись до миграции или провайдер не отдал usage), а не «бесплатно».
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_rub: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Данные пакета, не ставшие колонками (миграция 0015).
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Прогон, в котором получено решение (миграция 0001). NULL — запись до появления прогонов.
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("runs.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    order: Mapped[OrderModel] = relationship(back_populates="analyses")

    __table_args__ = (Index("ix_analyses_order_id", "order_id"),)

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f"<AnalysisModel id={self.id} order_id={self.order_id} "
            f"score={self.match_score} review={self.needs_review}>"
        )


class AuditRunModel(Base):
    """audit_runs --- журнал аудита (ТЗ §8). Пишется на каждый запуск, включая ошибки."""

    __tablename__ = "audit_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    # Дублирует order_id из input для быстрой выборки по заказу (техническое поле)
    order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input: Mapped[str | None] = mapped_column(Text, nullable=True)
    output: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("runs.id"), nullable=True, index=True
    )
    # Автор действия (миграция 0013): человек или ключ машины. NULL — записи до входа.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("ix_audit_runs_action", "action"),
        Index("ix_audit_runs_status", "status"),
        Index("ix_audit_runs_order_id", "order_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<AuditRunModel id={self.id} action={self.action!r} status={self.status!r}>"


class RunModel(Base):
    """runs --- прогон разбора (миграция 0001).

    Прогон --- это один осмысленный запуск: пачка заказов, ночная синхронизация, ручной
    прогон 20 заказов. Хранит условия, в которых получены решения, --- модель, версию
    промпта, профиль, --- и итог. Без него вопрос «что изменилось между прогонами»
    и «сколько стоил прогон» не отвечается: решения есть, а условий нет.
    """

    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), default="analyze_batch", nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("profiles.id"), nullable=True)
    orders_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    orders_review: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Расход прогона (миграция 0007). NULL — провайдер не вернул usage или цена не задана.
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_rub: Mapped[float | None] = mapped_column(Float, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (Index("ix_runs_started_at", "started_at"),)

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<RunModel id={self.id} kind={self.kind!r} status={self.status!r}>"


class SettingModel(Base):
    """settings --- правила работы, изменяемые пользователем (миграция 0008).

    Отдельная таблица, а не .env: правку делает владелец программы в окне настроек,
    без перезапуска и без доступа к файлам. Значение хранится строкой и приводится
    к типу через реестр правил --- так один механизм обслуживает и число, и слово.
    """

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_by: Mapped[str] = mapped_column(String(64), default="user", nullable=False)


class SettingAuditModel(Base):
    """settings_audit --- история изменений правил (миграция 0008)."""

    __tablename__ = "settings_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    changed_by: Mapped[str] = mapped_column(String(64), default="user", nullable=False)
    # Под каким пакетом правил сделано изменение (миграция 0015): без этого через месяц
    # не понять, чья это ставка — фрилансера или SLA поддержки.
    pack_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TimeNormModel(Base):
    """time_norms --- сколько часов уходит на тип задачи (миграция 0009).

    Норма нужна, чтобы оценивать заказ без ручного ввода часов каждый раз и чтобы
    показать распределение времени: сколько недели съедает боты, парсеры, интеграции.
    """

    __tablename__ = "time_norms"

    task_kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    hours: Mapped[float] = mapped_column(Float, nullable=False)
    keywords: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ResponseModel(Base):
    """responses --- журнал отправленных откликов и их цена (миграция 0010).

    Нужен, чтобы ответить на вопрос «сколько стоит один заказ на самом деле»:
    отклики на биржах платные, и цена попытки входит в экономику не меньше, чем часы работы.
    """

    __tablename__ = "responses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    cost_rub: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="sent", nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


# Повторный ответ на ту же заявку с той же площадки в тот же день — не второй факт,
# а исправление первого: на биржах отклик платный, двойной клик не должен стоить дважды.
Index(
    "ux_responses_order_platform_day",
    ResponseModel.order_id,
    ResponseModel.platform,
    func.date(ResponseModel.sent_at),
    unique=True,
)


class PlatformPreferenceModel(Base):
    """platform_preferences — с какими площадками пользователь работает (миграция 0011).

    Тариф площадки общий и лежит в данных, а выбор «беру отсюда заказы / не беру» — личное
    решение: он хранится в базе, чтобы окно не спрашивало одно и то же при каждом запуске.
    """

    __tablename__ = "platform_preferences"

    platform_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
