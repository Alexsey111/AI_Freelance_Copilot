"""Приём обращения: письмо или форма -> заявка (этап 5).

Правило, ради которого модуль отдельный: **канал не создаёт заявок напрямую**. И письмо,
и форма, и Telegram проходят один путь: нормализация -> `Order` -> идемпотентная запись ->
разбор. Иначе у каждого канала появляется своя логика дублей, и на третьем канале они
начинают расходиться.

Два правила приёма почты:

* **ответ в ветке дописывает тело**, а не создаёт новую заявку: ключ — корень ветки.
  Дописывание проверяет хеш текста, поэтому повторная доставка того же письма не даёт
  «дубль тела»;
* **вложения сохраняются на диск**, в заявке — опись (имя, размер, sha256, путь). Бинарь
  в базе раздувает её и ломает бэкап.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from app.domain.models.order import Order

logger = logging.getLogger(__name__)

# Сколько раз тело ветки может вырасти: защита от письма, которое дописывают бесконечно.
MAX_THREAD_BODY = 60_000


@dataclass(slots=True)
class IngestResult:
    order: Order
    created: bool
    body_appended: bool = False
    attachments: list[dict] | None = None


def _safe_dir(name: str) -> str:
    """Имя папки из ключа заявки: `<root@x>` на Windows — недопустимое имя файла."""
    cleaned = re.sub(r"[^\w.@-]+", "_", name or "order").strip("._") or "order"
    return cleaned[:80]


def _body_hash(text: str) -> str:
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()


def ingest_email(
    order_repo,
    message,
    *,
    attachments_dir: Path | None = None,
    save_attachments=None,
) -> IngestResult:
    """Письмо -> заявка. Ответ в ветке дописывается к первой заявке этой ветки.

    Сохранение вложений — слой хранения, а не домен: функция приходит параметром
    (`app.infrastructure.sources.email.save_attachments`). Иначе домен начинает
    импортировать инфраструктуру, и гейт слоёв справедливо падает.
    """
    order = message.to_order()
    saved: list[dict] = []
    if attachments_dir is not None and save_attachments is not None:
        saved = save_attachments(message, Path(attachments_dir) / _safe_dir(str(order.external_id)))
        if saved:
            order.attributes["attachments"] = saved

    # Хеш первого тела пишем сразу: иначе повторная доставка того же письма считается
    # «новым текстом в ветке» и дописывается второй раз.
    order.attributes["body_hashes"] = [_body_hash(order.description)]

    existing = order_repo.find_by_external_id(order.source, order.external_id)
    if existing is None:
        stored, created = order_repo.add_idempotent(order)
        return IngestResult(order=stored, created=created, attachments=order.attributes.get("attachments"))

    # Ветка уже есть: дописываем тело, если это новое письмо (по хешу), и обновляем опись.
    attributes = dict(existing.attributes or {})
    hashes = list(attributes.get("body_hashes") or [])
    new_hash = _body_hash(order.description)
    appended = False
    new_body = existing.description or ""
    if new_hash not in hashes:
        candidate = (new_body + "\n\n---\n" + (order.description or "")).strip()
        new_body = candidate[:MAX_THREAD_BODY]
        hashes.append(new_hash)
        appended = True
    message_ids = list(attributes.get("message_ids") or [])
    if order.external_id not in message_ids:
        message_ids.append(order.external_id)
    for item in order.attributes.get("attachments") or []:
        if item.get("sha256") not in {saved_item.get("sha256") for saved_item in attributes.get("attachments") or []}:
            attributes.setdefault("attachments", []).append(item)
    attributes["body_hashes"] = hashes
    attributes["message_ids"] = message_ids
    attributes["thread_key"] = order.external_id

    updated = order_repo.update_content(existing.id, description=new_body, attributes=attributes) or existing
    return IngestResult(
        order=updated,
        created=False,
        body_appended=appended,
        attachments=attributes.get("attachments"),
    )
