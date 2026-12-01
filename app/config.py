"""Конфигурация приложения.

Все значения читаются из переменных окружения / файла .env (см. .env.example).
Секреты (API-ключи) в репозиторий не попадают никогда.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
PROMPTS_DIR = BASE_DIR / "prompts"

DEFAULT_DATABASE_URL = f"sqlite:///{(DATA_DIR / 'app.db').as_posix()}"


class Settings(BaseSettings):
    """Настройки приложения (единственный источник конфигурации)."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Application ---
    app_env: str = "development"
    app_name: str = "AI Freelance Copilot"
    log_level: str = "INFO"

    # --- Storage ---
    database_url: str = DEFAULT_DATABASE_URL
    db_echo: bool = False

    # --- Каналы приёма (этап 5) ---
    # Секрет формы сайта: тело запроса подписывается HMAC-SHA256. Пусто — приём формы выключен,
    # а не «работает без подписи». Почта задаётся переменными EMAIL_HOST/EMAIL_USER/EMAIL_PASSWORD.
    form_secret: str = ""
    email_host: str = ""
    email_user: str = ""
    email_password: str = ""
    email_folder: str = "INBOX"

    # --- Отправка писем (этап 6): отчёт руководителю и алерты ---
    # SMTP_TLS=1 — STARTTLS на 587; SMTP_SSL=1 — сразу TLS на 465 (тогда SMTP_TLS не нужен).
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_tls: bool = True
    smtp_ssl: bool = False
    report_to: str = ""

    # --- LLM ---
    llm_provider: str = "mock"  # mock | openai
    llm_model: str = "gpt-4o-mini"
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_timeout_s: float = 60.0
    llm_temperature: float = 0.0
    llm_max_output_tokens: int = 1500
    # Прайс модели в рублях за миллион токенов (вход/выход). Не задан — стоимость пустая:
    # у облачной ollama usage есть, а цены нет; у локальной модели нет ни того, ни другого.
    llm_price_in_rub_per_1m: float | None = None
    llm_price_out_rub_per_1m: float | None = None

    # --- Бизнес-правила ручной проверки (ТЗ §13, §14, §29) ---
    default_profile_id: int = 1
    min_description_chars: int = 40
    match_score_review_threshold: float = 0.35
    llm_score_crosscheck_delta: float = 0.5
    min_draft_reply_chars: int = 80
    # Верхняя граница разумного бюджета: выше — заказ уходит человеку на проверку.
    # Ловит ошибки ввода цен на площадках («от 15 000 до 20 000» -> 1 500 020 000 ₽).
    budget_review_cap_rub: float = 500_000
    # --- Актуальность заказа (урок 2, миграция 0002) ---
    # Пороги в часах от публикации: до fresh — приоритет, до stale — можно,
    # от dead — не смотреть. Значения меняются настройкой, а не правкой кода.
    aging_fresh_hours: float = 6.0
    aging_stale_hours: float = 12.0
    aging_dead_hours: float = 24.0
    # Сколько часов решение может висеть в проверке, прежде чем это станет долгом.
    review_queue_overdue_hours: float = 12.0
    # --- Конкуренция по карточке (урок 2, миграция 0004) ---
    # От 10 откликов шанс мал, от 20 клиент их даже не прочитает.
    competition_max_responses: int = 10
    competition_hard_responses: int = 20
    # --- Ставка за час (миграция 0005) ---
    # Бюджет сам по себе ничего не говорит: 15 000 ₽ за 8 часов лучше 50 000 ₽ за 60.
    # Порог бюджета остаётся, но как «мягкий»: мелкий заказ проходит, если ставка высокая.
    min_rate_rub_per_hour: float = 1_500
    available_hours_per_week: float = 45.0
    # Режим порога: "hard" — только заказы не ниже порога профиля, "portfolio" — набор
    # на неделю: мелкие заказы проходят, если вместе дают цель и влезают в часы.
    budget_mode: str = "portfolio"
    # Цель недели в рублях: сколько должна дать неделя, чтобы её считать набранной.
    target_week_rub: float = 75_000.0

    # --- Frontend ---
    # 127.0.0.1, а не localhost: см. комментарий в frontend/streamlit/api_client.py
    backend_url: str = "http://127.0.0.1:8000"

    # --- Доступ (этап 1) ---
    # Первый администратор создаётся при старте, если пользователей ещё нет.
    # Пароль из настройки нужен для установки без человека; если пусто — пароль
    # генерируется и пишется в data/first-admin-password.txt.
    auth_bootstrap_username: str = "admin"
    auth_bootstrap_password: str | None = None
    # Сколько живёт сессия входа в часах. Короткая — меньше вреда от чужого ноутбука.
    auth_session_hours: float = 12.0
    # Разрешённые origin для браузера. `null` — локальное окно Electron (file://).
    cors_origins: str = (
        "http://127.0.0.1:8501,http://localhost:8501,http://127.0.0.1:8000,null"
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def is_test(self) -> bool:
        return self.app_env.lower() in {"test", "testing"}

    @property
    def is_production(self) -> bool:
        """/docs и /openapi.json в рабочей установке выключены (этап 1)."""
        return self.app_env.lower() in {"production", "prod"}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Кэшированный доступ к настройкам (переопределяется в тестах)."""
    return Settings()


# Домен получает настройки через протокол (app.domain.ports): здесь же — точка, где
# конкретная реализация регистрируется один раз для всей установки.
from app.domain.ports import set_settings_factory  # noqa: E402

set_settings_factory(get_settings)
