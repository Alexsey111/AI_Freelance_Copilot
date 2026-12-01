"""Реестр полей заявки: где живёт каждое поле и какие поля вообще допустимы.

Зачем: одно поле проходило через восемь мест — домен, вход API, схему ответа, роутер,
ORM-модель, миграцию, маппер и две формы интерфейса. Добавление «условий оплаты» требовало
девяти правок, и ничто не проверяло, что список в голове разработчика совпадает со схемой
базы. Реестр в `packs/<пакет>/pack.json` делает это проверяемым: у каждого поля либо
колонка, либо место в `attributes`, а паритет «реестр ↔ колонки» проверяется тестом.

Правило: поле, которое не описано в реестре, в систему не попадает. Иначе «attributes»
превратится в свалку безымянных ключей, и через месяц никто не скажет, что такое
`attr_flag_2`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

PACKS_DIR = Path(__file__).resolve().parent.parent.parent / "packs"

# Тип поля — не проверка значения, а подсказка интерфейсу и основа валидации attributes.
FIELD_TYPES = ("text", "money", "number", "int", "url", "datetime", "bool")


class RegistryError(RuntimeError):
    """Реестр не читается или противоречит себе: это ошибка поставки, а не пользователя."""


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    label: str
    type: str = "text"
    required: bool = False
    # Колонка ORM-модели заявки; None — поле живёт в attributes.
    column: str | None = None

    @property
    def in_attributes(self) -> bool:
        return self.column is None


@dataclass(frozen=True, slots=True)
class FieldRegistry:
    pack_id: str
    label: str
    fields: tuple[FieldSpec, ...]
    rules: tuple[str, ...] = ()

    def field(self, name: str) -> FieldSpec | None:
        for spec in self.fields:
            if spec.name == name:
                return spec
        return None

    def column_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(spec for spec in self.fields if spec.column is not None)

    def attribute_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(spec for spec in self.fields if spec.in_attributes)

    def names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.fields)

    def attribute_names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.attribute_fields())


def _pack_path(pack_id: str) -> Path:
    return PACKS_DIR / pack_id / "pack.json"


@lru_cache(maxsize=8)
def load_registry(pack_id: str = "freelance") -> FieldRegistry:
    """Прочитать реестр пакета. Ошибка чтения — RegistryError, а не молчаливый пустой список."""
    path = _pack_path(pack_id)
    if not path.exists():
        if pack_id == "freelance":
            raise RegistryError(f"нет файла реестра полей: {path}")
        logger.warning("пакет %s без реестра полей — беру фриланс", pack_id)
        return load_registry("freelance")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RegistryError(f"реестр {path} не разбирается: {exc}") from exc

    fields: list[FieldSpec] = []
    seen: set[str] = set()
    for item in raw.get("fields", []):
        name = str(item.get("name", "")).strip()
        if not name:
            raise RegistryError(f"{path}: поле без имени")
        if name in seen:
            raise RegistryError(f"{path}: поле «{name}» описано дважды")
        seen.add(name)
        kind = str(item.get("type", "text"))
        if kind not in FIELD_TYPES:
            raise RegistryError(f"{path}: у поля «{name}» неизвестный тип «{kind}»")
        fields.append(
            FieldSpec(
                name=name,
                label=str(item.get("label") or name),
                type=kind,
                required=bool(item.get("required", False)),
                column=item.get("column"),
            )
        )
    return FieldRegistry(
        pack_id=str(raw.get("id") or pack_id),
        label=str(raw.get("label") or pack_id),
        fields=tuple(fields),
        rules=tuple(str(item) for item in raw.get("rules", [])),
    )


def validate_attributes(registry: FieldRegistry, attributes: dict | None) -> dict:
    """Проверить дополнительные поля заявки по реестру.

    Причины отказа проговариваются по-человечески: агент, который кладёт поле
    `budget`, должен узнать, что оно называется `budget_min`, а не получить 422 без текста.
    """
    if not attributes:
        return {}
    clean: dict = {}
    unknown: list[str] = []
    misplaced: list[str] = []
    for name, value in attributes.items():
        spec = registry.field(name)
        if spec is None:
            unknown.append(name)
            continue
        if spec.column is not None:
            misplaced.append(f"{name} (есть колонка «{spec.column}», кладите в поле запроса)")
            continue
        clean[name] = value
    problems: list[str] = []
    if unknown:
        allowed = ", ".join(registry.attribute_names()) or "—"
        problems.append(f"неизвестные поля: {', '.join(unknown)}; допустимо: {allowed}")
    if misplaced:
        problems.append(f"поля не для attributes: {', '.join(misplaced)}")
    if problems:
        raise ValueError("; ".join(problems))
    return clean
