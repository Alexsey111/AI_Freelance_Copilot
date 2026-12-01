"""Порты домена: то, что домену нужно от внешнего мира, без знания о его устройстве.

Правило, ради которого этот файл существует: `app/domain` не импортирует
`app.config`, `app.infrastructure` и `app.api`. Настройки, журнал вызовов и часы приходят
сюда как протоколы; конкретику подставляет корень сборки (`app/main.py`, `app/api/dependencies.py`).

Почему фабрика настроек, а не «передавайте всегда»: сервисы создаются в четырёх местах
(API, CLI, старт приложения, тесты), и требование явного аргумента в каждом из них даёт
`None` в тестах и падение в проде на забытом месте. Фабрика регистрируется один раз
в `app/config.py`; домен видит протокол и точку получения по умолчанию.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable


@runtime_checkable
class SettingsLike(Protocol):
    """Настройки установки в том объёме, который домену действительно нужен.

    Список намеренно короткий: всё, что относится к решению по заявке, живёт в правилах
    (`RulesProvider`), а не в конфиге. Конфиг отвечает за установку: где база, как
    зовут первого админа, сколько живёт сессия.
    """

    database_url: str
    auth_bootstrap_username: str
    auth_bootstrap_password: str
    auth_session_hours: int
    min_description_chars: int


_settings_factory: Callable[[], SettingsLike] | None = None


def set_settings_factory(factory: Callable[[], SettingsLike]) -> None:
    """Зарегистрировать источник настроек по умолчанию (вызывает `app.config`)."""
    global _settings_factory
    _settings_factory = factory


def default_settings() -> SettingsLike:
    """Настройки по умолчанию; без регистрации — понятная ошибка, а не `None`."""
    if _settings_factory is None:
        raise RuntimeError(
            "настройки по умолчанию не зарегистрированы: вызовите set_settings_factory "
            "(обычно это делает app.config при импорте) или передайте settings явно"
        )
    return _settings_factory()


@runtime_checkable
class CallLogger(Protocol):
    """Куда писать строку о вызове модели. Домен знает только этот метод."""

    def __call__(self, **fields) -> dict: ...
