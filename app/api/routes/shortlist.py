"""Подборка заказов под профиль через API: что взять и почему.

Отдельный маршрут, а не флаг у списка: у подборки своя логика и своя цена ошибки —
она отвечает на вопрос «с чего начать», а не «что вообще есть».
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.api.dependencies import get_app_settings, get_order_service, get_session
from app.domain.rules_provider import RulesProvider
from app.domain.shortlist import VERDICT_LABELS, Thresholds, build_shortlist
from app.infrastructure.database.repositories.profile_repository import ProfileRepository
from app.infrastructure.database.repositories.settings_repository import SettingsRepository

router = APIRouter(tags=["shortlist"])


class FitOut(BaseModel):
    order_id: int
    title: str
    verdict: str
    verdict_label: str
    score: int
    matched_skills: list[str]
    reasons: list[str]
    budget: float | None = None
    responses: int | None = None
    age_hours: float | None = None


class ShortlistOut(BaseModel):
    items: list[FitOut]
    considered: int
    skills: list[str]
    min_budget_rub: float
    note: str


@router.get("/orders/shortlist", response_model=ShortlistOut, summary="Подборка под профиль")
def shortlist(
    limit: int = Query(10, ge=1, le=50),
    include_skipped: bool = Query(False),
    considered: int = Query(200, ge=1, le=1000),
    session=Depends(get_session),
    service=Depends(get_order_service),
    settings=Depends(get_app_settings),
) -> ShortlistOut:
    profile = ProfileRepository(session).get_active()
    skills = profile.normalized_skills if profile else []
    # Все пороги — из одного источника правил (окно настроек), а не из констант кода:
    # раньше здесь жили 6/12/24 ч, 10/20 откликов и 50 000 ₽, и настройка влияла
    # только на подпись в интерфейсе.
    rules = RulesProvider(repository=SettingsRepository(session), settings=settings)
    preferences = profile.preferences if profile else {}
    raw_budget = preferences.get("min_budget_rub") or preferences.get("min_budget")
    # Профиль исполнителя задаёт требование человека и главнее правила; если не задал —
    # работает значение из окна.
    min_budget = (
        float(raw_budget)
        if raw_budget
        else (rules.number("min_order_budget_rub") or 50_000.0)
    )
    thresholds = Thresholds(
        min_budget_rub=min_budget,
        fresh_hours=rules.number("aging_fresh_hours") or 6.0,
        stale_hours=rules.number("aging_stale_hours") or 12.0,
        dead_hours=rules.number("aging_dead_hours") or 24.0,
        crowded_responses=rules.integer("competition_max_responses") or 10,
        hopeless_responses=rules.integer("competition_hard_responses") or 20,
    )

    result = service.list_orders(page=1, page_size=considered, write_audit=False)
    fits = build_shortlist(
        result.items,
        skills=skills,
        thresholds=thresholds,
        limit=limit,
        include_skipped=include_skipped,
    )
    return ShortlistOut(
        items=[
            FitOut(
                order_id=fit.order_id,
                title=fit.title,
                verdict=fit.verdict,
                verdict_label=VERDICT_LABELS.get(fit.verdict, fit.verdict),
                score=fit.score,
                matched_skills=fit.matched_skills,
                reasons=fit.reasons,
                budget=fit.budget,
                responses=fit.responses,
                age_hours=fit.age_hours,
            )
            for fit in fits
        ],
        considered=len(result.items),
        skills=skills,
        min_budget_rub=min_budget,
        note="Подборка — это чтение за вас, а не отправка отклика: решает человек.",
    )
