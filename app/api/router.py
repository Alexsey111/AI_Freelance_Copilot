"""Сборка всех роутов API в один v1-роутер."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.routes import (
    analysis,
    api_keys,
    audit,
    auth,
    health,
    ingest,
    orders,
    pack,
    platforms,
    profiles,
    reports,
    responses,
    review,
    runs,
    settings,
    shortlist,
    sources,
    time_norms,
    users,
)

api_v1 = APIRouter(prefix="/api/v1")
# Подборка регистрируется до /orders/{order_id}: иначе «shortlist» пытаются прочитать
# как номер заказа и маршрут отвечает 422 вместо списка.
api_v1.include_router(shortlist.router)
api_v1.include_router(orders.router)
api_v1.include_router(ingest.router)
api_v1.include_router(reports.router)
api_v1.include_router(analysis.router)
api_v1.include_router(review.router)
api_v1.include_router(audit.router)
api_v1.include_router(runs.router)
api_v1.include_router(health.router)
api_v1.include_router(profiles.router)
api_v1.include_router(settings.router)
api_v1.include_router(pack.router)
api_v1.include_router(time_norms.router)
api_v1.include_router(responses.router)
api_v1.include_router(platforms.router)
api_v1.include_router(sources.router)
api_v1.include_router(auth.router)
api_v1.include_router(users.router)
api_v1.include_router(api_keys.router)
