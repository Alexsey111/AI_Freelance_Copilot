"""Активный пакет правил: как система называет свои показатели и разделы.

Смысл: один и тот же движок продаётся как «входящие заявки» компании и как разбор
фриланс-заказов исполнителю. Если подписи живут в коде экрана, панель компании пишет
«фриланс» и «отклик», и заказчик видит чужой продукт. Поэтому экран спрашивает пакет.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.dependencies import get_session
from app.domain.pack import pack_by_id
from app.infrastructure.database.repositories.profile_repository import ProfileRepository

router = APIRouter(prefix="/pack", tags=["pack"])


def active_pack_id(session: Session) -> str:
    profile = ProfileRepository(session).get_active()
    preferences = (profile.preferences if profile else {}) or {}
    return str(preferences.get("pack_id") or "freelance")


@router.get(
    "",
    summary="Активный пакет и его слова для панели",
    description=(
        "Подзаголовок экрана и названия показателей на языке домена. Экран не хранит "
        "своих подписей: иначе «входящие заявки» показывали бы «отклик»."
    ),
)
def active_pack(session: Session = Depends(get_session)) -> dict[str, object]:
    pack = pack_by_id(active_pack_id(session))
    return {
        "id": pack.id,
        "label": pack.label,
        "analysis_title": pack.panel_text("analysis_title", "Разбор заявки"),
        "uses_profile_matching": pack.uses_profile_matching,
        "subtitle": pack.panel_text("subtitle"),
        "kpi": pack.panel_kpi_all(),
        "decisions": list(pack.decisions()),
        "words": pack.words(),
        # Общее решение (apply/skip/review) -> слово пакета: таблица заявок пишет
        # «принять в работу», а не «откликаться», когда пакет не фриланс.
        "decision_words": pack.decision_words(),
    }
