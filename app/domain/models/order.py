"""Доменная модель заказа (ТЗ §5.1) и его жизненный цикл (ТЗ §27, §28)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class OrderStatus(str, Enum):
    """Фиксированный набор статусов заказа (ТЗ §27). Произвольные строки не используются."""

    NEW = "new"
    ANALYZING = "analyzing"
    ANALYZED = "analyzed"
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    ERROR = "error"
    # Вызов модели упал (сеть/лимит/таймаут): заявка НЕ разобрана и подлежит повтору.
    # Отдельно от ERROR: ошибка — это про заявку, analysis_failed — про провайдера.
    ANALYSIS_FAILED = "analysis_failed"


class OrderSource(str, Enum):
    """Источник заказа. На MVP используется только MANUAL, остальное --- задел (ТЗ §5.1, §18)."""

    MANUAL = "manual"
    FLRU = "flru"
    KWORK = "kwork"
    FREELANCE_RU = "freelance_ru"
    TELEGRAM = "telegram"
    RSS = "rss"
    API = "api"
    WEBHOOK = "webhook"
    # Каналы приёма (этап 5). Без них заявка, принятая почтой или формой, не может быть
    # создана через API, и отчёт по каналам показывает то, чего API не умеет.
    EMAIL = "email"
    FORM = "form"


@dataclass(slots=True)
class Order:
    """Заказ в едином доменном виде. Бизнес-логика не знает, откуда он пришёл."""

    id: int | None = None
    external_id: str | None = None
    source: str = OrderSource.MANUAL.value
    title: str = ""
    description: str = ""
    budget_min: float | None = None
    budget_max: float | None = None
    currency: str = "RUB"
    url: str | None = None
    client_name: str | None = None
    status: str = OrderStatus.NEW.value
    needs_review: bool = False
    raw_input: dict | None = None
    # Дополнительные поля пакета: только те, что перечислены в реестре полей.
    attributes: dict = field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # Когда заказ опубликован на площадке и когда он попал в ручную проверку.
    # Это разные часы: первый истекает от конкуренции, второй — наш долг.
    published_at: datetime | None = None
    queued_at: datetime | None = None
    # Сколько смотрели карточку и сколько уже откликнулось. None — данных нет.
    views: int | None = None
    responses: int | None = None
    # Оценка трудозатрат в часах: без неё нельзя посчитать ставку ₽/час.
    estimated_hours: float | None = None
    # Окно набора: когда взяли и когда сдать. Без срока окно считается скользящим.
    accepted_at: datetime | None = None
    deadline_at: datetime | None = None
    # Сколько раз запускали разбор этой заявки (миграция 0012). Растёт при каждом
    # запуске и обнуляется успешным анализом: по нему видно, что заявка «зациклилась».
    analysis_attempts: int = 0

    @property
    def full_text(self) -> str:
        """Текст, который уходит в анализ: заголовок + описание."""
        return f"{self.title}\n{self.description}".strip()

    @property
    def has_budget(self) -> bool:
        return self.budget_min is not None or self.budget_max is not None

    def missing_data(
        self, min_description_chars: int = 40, require_budget: bool = True
    ) -> list[str]:
        """Каких критически важных данных не хватает (ТЗ §13, §14 случай 1).

        Возвращает список человекочитаемых причин. Пустой список = данных достаточно.
        Отсутствующие данные НЕ додумываются (ТЗ §29.2).
        `require_budget=False` — для домена входящих заявок: в опте бюджет часто
        не называют в первом письме, и это не повод останавливать разбор.
        """
        missing: list[str] = []
        if not self.title.strip():
            missing.append("не указано название заказа")
        if len(self.description.strip()) < min_description_chars:
            missing.append("описание слишком короткое / не указан объём работ")
        if require_budget and not self.has_budget:
            missing.append("не указан бюджет")
        return missing
