"""Приём заявок каналами: форма с подписью и письмо (этап 5).

Почему вебхук, а не «пусть фронтенд вызовет /orders под токеном»: форму ставят на сайт
заказчика, и токен администратора там жить не должен. Поэтому у формы свой секрет и своя
подпись: тело запроса подписывается HMAC-SHA256, без подписи заявка не создаётся.

Границы, которые здесь зафиксированы:
* секрет не задан — форма выключена (503), а не «работает без подписи»;
* подпись сравнивается в постоянное время (`compare_digest`);
* повтор того же тела с тем же `X-Request-Id` не создаёт вторую заявку;
* `X-Request-Id` обязателен: без него идемпотентности нет, и двойной клик пользователя
  становится двумя заявками.
"""

from __future__ import annotations

import hashlib
import hmac
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from app.api.dependencies import get_app_settings, get_order_service
from app.config import Settings
from app.domain.models.order import Order
from app.domain.services.order_service import OrderService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ingest", tags=["ingest"])

BODY_LIMIT = 20_000


def sign_body(secret: str, body: bytes) -> str:
    """Подпись тела: `sha256=...` — так её видно в заголовке и легко проверить в чужом коде."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    expected = sign_body(secret, body)
    return hmac.compare_digest(expected, signature.strip())


@router.post(
    "/form",
    summary="Заявка с формы сайта (подпись HMAC)",
    description=(
        "Принимает JSON формы, подписанный HMAC-SHA256 секретом установки "
        "(заголовок X-Signature: sha256=...). Заголовок X-Request-Id обязателен: "
        "по нему повторная отправка формы не создаёт вторую заявку."
    ),
)
async def ingest_form(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
    settings: Settings = Depends(get_app_settings),
    service: OrderService = Depends(get_order_service),
):
    secret = (getattr(settings, "form_secret", "") or "").strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Приём формы не настроен: задайте FORM_SECRET в настройках установки",
        )
    body = await request.body()
    if not body:
        raise HTTPException(status_code=422, detail="Пустое тело запроса")
    if not verify_signature(secret, body, x_signature):
        raise HTTPException(status_code=401, detail="Подпись не совпала: проверьте FORM_SECRET и X-Signature")
    if not x_request_id:
        raise HTTPException(
            status_code=422,
            detail="Нужен заголовок X-Request-Id: без него повтор формы создаст вторую заявку",
        )

    import json

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=422, detail="Тело должно быть JSON в UTF-8") from None

    name = str(payload.get("name") or "").strip()
    contact = str(payload.get("contact") or "").strip()
    text = str(payload.get("message") or payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Пустое сообщение: нечего разбирать")

    order = Order(
        title=(str(payload.get("subject") or "").strip() or f"Заявка с формы: {name or contact or 'без имени'}")[:120],
        description=text[:BODY_LIMIT],
        client_name=name or contact or None,
        source="form",
        external_id=f"form-{x_request_id.strip()[:64]}",
        currency="RUB",
        attributes={
            "client": name or contact or "",
            "channel": "form",
            "request_type": "заявка с сайта",
            "urgency": str(payload.get("urgency") or "обычная"),
            "contact": contact,
        },
    )
    existing = service.orders.find_by_external_id(order.source, order.external_id)
    if existing is not None:
        return {
            "order_id": existing.id,
            "created": False,
            "detail": "Заявка с таким X-Request-Id уже принята",
        }
    stored, created = service.orders.add_idempotent(order)
    stored.attributes = order.attributes
    service.orders.session.commit()
    logger.info("заявка с формы: #%s (created=%s)", stored.id, created)
    return {"order_id": stored.id, "created": created}
