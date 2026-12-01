"""Совместимый фасад: контракт источника и нормализация живут в домене.

Любой источник (API, FL.ru, Kwork, RSS, Telegram) приводит данные к `ExternalOrder`,
а нормализацию в доменный `Order` делает домен — иначе бизнес-логика начинает зависеть
от того, откуда пришёл заказ. Реализация — `app.domain.sources`; здесь реэкспорт.
"""

from app.domain.sources import (  # noqa: F401
    ExternalOrder,
    OrderSource,
    normalize_external_order,
)
