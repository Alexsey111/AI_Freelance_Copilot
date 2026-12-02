"""Единственный источник чисел, по которым система принимает решения.

Зачем: до этого шва анализ читал `app.config`, подборка — свои константы в коде, а окно
настроек писало в базу. Владелец ставил 3000 ₽/ч в окне, а движок продолжал считать по
1500 — и это не баг интерфейса, а два разных источника одной величины.

Порядок источников: база (то, что владелец поменял в окне) -> настройки установки
(окружение из `app.config`) -> значение по умолчанию из реестра `RULES`.
Пак (этап 3, `pack.json`) встаёт третьим, между окружением и умолчанием; место под него
оставлено явным параметром, чтобы не переписывать вызовы.

Провайдер кэширует значения на время своей жизни: пачка из 50 заявок не должна делать
50 одинаковых запросов к базе. `invalidate()` — когда значение поменяли внутри процесса.
"""

from __future__ import annotations

import logging

from app.domain.rules import RULES, Rule

logger = logging.getLogger(__name__)


class RulesError(KeyError):
    """Ключа нет в реестре: это ошибка кода, а не настройки."""


class RulesProvider:
    """Значения правил с приоритетом «база -> установка -> пак -> умолчание»."""

    def __init__(self, repository=None, settings=None, pack: dict | None = None) -> None:
        self.repository = repository
        self.settings = settings
        self.pack = pack or {}
        self._cache: dict[str, object] = {}

    # --- чтение ---------------------------------------------------------
    def get(self, key: str) -> object:
        """Значение правила. Неизвестный ключ — ошибка, а не «молча None»."""
        if key in self._cache:
            return self._cache[key]
        rule = RULES.get(key)
        if rule is None:
            raise RulesError(f"Неизвестное правило: {key}")
        value = self._from_database(key, rule)
        if value is None:
            value = self._from_settings(key)
        if value is None:
            value = self._from_pack(key, rule)
        if value is None:
            value = rule.default
        self._cache[key] = value
        return value

    def number(self, key: str) -> float | None:
        value = self.get(key)
        if value is None:
            return None
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            logger.warning("правило %s = %r не число, беру умолчание", key, value)
            return None if RULES[key].default is None else float(RULES[key].default)  # type: ignore[arg-type]

    def integer(self, key: str) -> int | None:
        value = self.number(key)
        return None if value is None else int(value)

    def text(self, key: str) -> str:
        value = self.get(key)
        return "" if value is None else str(value)

    def all(self) -> dict[str, object]:
        """Все известные ключи — для тестов пака и экрана настроек."""
        return {key: self.get(key) for key in RULES}

    def invalidate(self) -> None:
        self._cache.clear()

    # --- источники ------------------------------------------------------
    def _from_database(self, key: str, rule: Rule) -> object | None:
        if self.repository is None:
            return None
        try:
            resolved = self.repository.resolve({}).get(key)
        except Exception:  # noqa: BLE001 - база может быть ещё без таблицы настроек
            logger.warning("настройки недоступны, беру установку/умолчание", exc_info=True)
            return None
        if resolved is None or resolved.raw is None:
            return None
        # `resolve()` отдаёт и умолчание реестра, помечая его источником. Если это умолчание,
        # оно не должно перебивать пакет: иначе `defaults` из `pack.json` не работают никогда —
        # проверено на пакете с собственными значениями по умолчанию.
        if str(getattr(resolved, "source", "")) in {"default", "по умолчанию"}:
            return None
        try:
            return rule.coerce(resolved.raw)
        except ValueError:
            logger.warning(
                "правило %s = %r не разобрано (%s), беру ниже", key, resolved.raw, rule.kind
            )
            return None

    def _from_settings(self, key: str) -> object | None:
        if self.settings is None:
            return None
        return getattr(self.settings, key, None)

    def _from_pack(self, key: str, rule: Rule) -> object | None:
        if key not in self.pack:
            return None
        try:
            return rule.coerce(str(self.pack[key]))
        except ValueError:
            logger.warning("в паке правило %s = %r не разобрано", key, self.pack[key])
            return None
