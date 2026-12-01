"""Сервис ИИ-анализа --- центральная часть проекта.

Ключевой архитектурный принцип (ТЗ §15):
    LLM говорит, ЧТО СИСТЕМА СЧИТАЕТ.
    Бизнес-правила этого модуля решают, ЧТО СИСТЕМЕ РАЗРЕШЕНО СДЕЛАТЬ.

Поэтому ни один флаг вида "send_message" из модели не принимается: любое решение
о действии проходит через review, а результат, ушедший на ручную проверку,
гарантированно безопасен (без выдуманного скора и без готового отклика).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from app.config import Settings, get_settings
from app.domain.intake import intake_facts
from app.domain.matching import extract_skills, match_order_to_profile
from app.domain.models.analysis import (
    Analysis,
    AnalysisResult,
    Recommendation,
    ReviewStatus,
)
from app.domain.models.audit import AuditStatus
from app.domain.models.order import Order, OrderStatus
from app.domain.services.audit_service import AuditService, AuditTimer
from app.infrastructure.llm.base import (
    PROMPT_VERSION,
    LLMError,
    LLMInvalidResponseError,
    LLMTimeoutError,
    LLMUnavailableError,
    truncate_raw,
)
from app.infrastructure.llm.call_log import call_cost, call_prices, log_call
from app.infrastructure.llm.retry import NEEDS_HUMAN, RETRY_LATER, classify

logger = logging.getLogger(__name__)

ACTION_ANALYZE = "analyze_order"


@dataclass(slots=True)
class AnalyzeOutcome:
    """Результат анализа, отданный наружу (API/UI)."""

    analysis: Analysis
    result: AnalysisResult
    order: Order
    duration_ms: int
    provider: str
    model: str
    audit_status: str


class AnalysisService:
    def __init__(
        self,
        order_repository,
        profile_repository,
        analysis_repository,
        audit_service: AuditService,
        llm_provider,
        settings: Settings | None = None,
        run_repository=None,
        session=None,
    ) -> None:
        self.orders = order_repository
        self.profiles = profile_repository
        self.analyses = analysis_repository
        self.audit = audit_service
        self.llm = llm_provider
        self.settings = settings or get_settings()
        # Необязателен: анализ работает и без прогона, просто расход тогда некуда писать.
        self.runs = run_repository
        # Сессия нужна только для того, чтобы закрывать транзакцию на границах вызова
        # модели: до await — статус analyzing, после — результат. Всё остальное делают
        # репозитории.
        self.session = session

    def _commit(self) -> None:
        """Короткая транзакция на границе. Без сессии (юнит-вызов) — просто flush."""
        if self.session is not None:
            self.session.commit()

    # --- Endpoint №3: ИИ-обработка (ТЗ §11) ---
    async def analyze_order(self, order_id: int, profile_id: int | None = None) -> AnalyzeOutcome:
        timer = AuditTimer.start()
        order = self.orders.get(order_id)
        if order is None:
            self.audit.record(
                ACTION_ANALYZE,
                input_payload={"order_id": order_id, "profile_id": profile_id},
                status=AuditStatus.ERROR.value,
                error=f"Заказ #{order_id} не найден",
                duration_ms=timer.duration_ms,
                order_id=order_id,
            )
            raise LookupError(f"Заказ #{order_id} не найден")

        profile = (
            self.profiles.get(profile_id) if profile_id is not None else self.profiles.get_active()
        )
        if profile is None:
            self.audit.record(
                ACTION_ANALYZE,
                input_payload={"order_id": order_id, "profile_id": profile_id},
                status=AuditStatus.ERROR.value,
                error="Профиль исполнителя не найден",
                duration_ms=timer.duration_ms,
                order_id=order_id,
            )
            raise LookupError("Профиль исполнителя не найден")

        prompt_version = getattr(self.llm, "prompt_version", PROMPT_VERSION)
        audit_input = {
            "order_id": order_id,
            "profile_id": profile.id,
            "provider": getattr(self.llm, "name", "unknown"),
            "model": getattr(self.llm, "model", "unknown"),
            "prompt_version": prompt_version,
        }

        # Заказ ушёл в обработку (жизненный цикл ТЗ §28). Статус фиксируется ДО вызова
        # модели: иначе транзакция живёт весь вызов (до 60 с), и любой второй писатель
        # получает `database is locked`; упавший процесс оставляет заявку в «analyzing»,
        # а не в «нет анализа» — её подхватывает фильтр «нет валидного анализа».
        attempts = self.orders.mark_analysis_started(order_id)
        self._commit()

        try:
            llm_result = await self.llm.analyze_order(order, profile)
        except LLMError as exc:
            return self._handle_llm_error(
                order, profile, exc, timer, audit_input, prompt_version, attempts
            )

        # Слой бизнес-правил поверх мнения модели (ТЗ §15).
        decision = self._apply_business_rules(order, profile, llm_result)
        analysis = self._persist(
            order=order,
            profile_id=profile.id,
            result=decision.result,
            raw_output=self._raw_output(),
            prompt_version=prompt_version,
            error=decision.error,
        )
        order_after = self._update_order_status(order, decision.result)
        self._finish_attempts(order.id)

        status = (
            AuditStatus.REVIEW.value if decision.result.needs_review else AuditStatus.SUCCESS.value
        )
        call = self._log_llm_call("ok", timer)
        self.audit.record(
            ACTION_ANALYZE,
            input_payload=audit_input,
            output_payload={
                "analysis_id": analysis.id,
                "match_score": decision.result.match_score,
                "recommendation": decision.result.recommendation.value,
                "needs_review": decision.result.needs_review,
                "review_reason": decision.result.review_reason,
                "business_rules_applied": decision.applied_rules,
                "deterministic_score": decision.deterministic_score,
                "provider_attempts": getattr(self.llm, "last_attempts", None),
                "analysis_attempts": attempts,
                "llm_request_id": call["request_id"],
                "tokens_in": call["tokens_in"],
                "tokens_out": call["tokens_out"],
                "cost_rub": call["cost_rub"],
                "price_in_rub_per_1m": call["price_in_rub_per_1m"],
                "price_out_rub_per_1m": call["price_out_rub_per_1m"],
            },
            status=status,
            duration_ms=timer.duration_ms,
            order_id=order_id,
        )
        # Результат виден другим читателям сразу, а не после закрытия HTTP-запроса.
        self._commit()
        return AnalyzeOutcome(
            analysis=analysis,
            result=decision.result,
            order=order_after,
            duration_ms=timer.duration_ms,
            provider=getattr(self.llm, "name", "unknown"),
            model=getattr(self.llm, "model", "unknown"),
            audit_status=status,
        )

    # ------------------------------------------------------------------ #
    # Бизнес-правила (решение системы, а не модели)
    # ------------------------------------------------------------------ #
    @dataclass(slots=True)
    class _Decision:
        result: AnalysisResult
        applied_rules: list[str]
        deterministic_score: float | None = None
        error: str | None = None

    @staticmethod
    def _skill_lexicon(profile) -> dict[str, tuple[str, ...]] | None:
        """Лексикон навыков/товаров из профиля.

        Фриланс-профилю он не нужен: там канонический IT-лексикон в `matching.py`.
        Компании без своего лексикона (опт, производство, услуги) получают None —
        и детерминированное сопоставление честно скажет «не удалось определить»,
        а не подставит IT-навыки.
        """
        raw = (getattr(profile, "preferences", None) or {}).get("skill_lexicon")
        if not isinstance(raw, dict) or not raw:
            return None
        lexicon: dict[str, tuple[str, ...]] = {}
        for skill, aliases in raw.items():
            if not skill or not aliases:
                continue
            lexicon[str(skill)] = tuple(str(alias) for alias in aliases if str(alias).strip())
        return lexicon or None

    @staticmethod
    def _budget_floor(profile) -> float | None:
        """Минимальный бюджет из профиля исполнителя.

        Принимаются оба написания: `min_budget_rub` (профиль агента) и `min_budget`
        (профиль по умолчанию в ядре). Нет значения или оно нечисловое — правила нет.
        """
        preferences = getattr(profile, "preferences", None) or {}
        raw = preferences.get("min_budget_rub", preferences.get("min_budget"))
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _apply_business_rules(self, order: Order, profile, llm_result: AnalysisResult) -> _Decision:
        applied: list[str] = []
        order_skills = extract_skills(order.full_text, self._skill_lexicon(profile))
        deterministic = match_order_to_profile(order_skills, profile.normalized_skills)

        # Правило 1 (ТЗ §13, §14.1): не хватает критически важных данных.
        # В домене заявок бюджет может не называться — профиль это разрешает.
        preferences = getattr(profile, "preferences", None) or {}
        missing = order.missing_data(
            self.settings.min_description_chars,
            require_budget=bool(preferences.get("require_budget", True)),
        )
        if missing:
            applied.append("missing_critical_data")
            return self._Decision(
                result=AnalysisResult.review_fallback(
                    "; ".join(missing), "Недостаточно данных для надёжной оценки"
                ),
                applied_rules=applied,
                deterministic_score=deterministic.score,
            )

        # Правило 1.2: бюджет заказа ниже минимума из профиля — детерминированный отказ.
        # Порог живёт в профиле (preferences.min_budget_rub), а не в промпте: для модели это
        # подсказка, и она может предложить заведомо убыточный заказ с готовым черновиком.
        budget_floor = self._budget_floor(profile)
        order_budget_top = order.budget_max if order.budget_max is not None else order.budget_min
        if (
            budget_floor is not None
            and order_budget_top is not None
            and order_budget_top < budget_floor
        ):
            applied.append("budget_below_profile_minimum")
            return self._Decision(
                result=AnalysisResult(
                    match_score=None,
                    recommendation=Recommendation.SKIP,
                    reason=(
                        f"Бюджет заказа {order_budget_top:.0f} ₽ ниже минимума профиля "
                        f"{budget_floor:.0f} ₽"
                    ),
                    matched_skills=llm_result.matched_skills,
                    missing_skills=llm_result.missing_skills,
                    draft_reply=None,
                    needs_review=False,
                    review_reason=None,
                ),
                applied_rules=applied,
                deterministic_score=deterministic.score,
            )

        # Правило 1.3: бюджет выше разумного предела — вероятная ошибка ввода (например,
        # диапазон «от 15 000 до 20 000» склеился в 1 500 020 000 ₽ на стороне площадки).
        # Такой заказ нельзя молча ни откликать, ни отбрасывать: решает человек.
        # В домене заявок это правило не работает: 1,2 млн — не ошибка ввода, а крупная
        # сделка, и её обрабатывает отдельное правило (см. ниже).
        domain = preferences.get("domain")
        cap = self.settings.budget_review_cap_rub
        if domain != "intake" and cap and order_budget_top is not None and order_budget_top > cap:
            applied.append("budget_above_review_cap")
            return self._Decision(
                result=AnalysisResult(
                    match_score=None,
                    recommendation=Recommendation.REVIEW,
                    reason=(
                        f"Бюджет заказа {order_budget_top:.0f} ₽ выше предела {cap:.0f} ₽ — "
                        "проверьте, нет ли ошибки в данных заказа"
                    ),
                    matched_skills=llm_result.matched_skills,
                    missing_skills=llm_result.missing_skills,
                    draft_reply=None,
                    needs_review=True,
                    review_reason=(
                        f"Бюджет {order_budget_top:.0f} ₽ выше предела {cap:.0f} ₽: "
                        "возможна ошибка в данных заказа"
                    ),
                ),
                applied_rules=applied,
                deterministic_score=deterministic.score,
            )

        # Правило 1.4 (домен заявок): факты, которые система считает сама.
        # Регион, отсрочка и крупная сумма — не «мнение модели», а проверяемые условия:
        # на живом прогоне модель назвала отсрочку 21 день «больше 30» и ушла в проверку
        # по ложной причине. Теперь числа считаются здесь и попадают в промпт как факты.
        if domain == "intake":
            facts = intake_facts(order, profile)
            if facts["region_status"] == "outside":
                applied.append("region_out_of_service_area")
                return self._Decision(
                    result=AnalysisResult(
                        match_score=None,
                        recommendation=Recommendation.REVIEW,
                        reason=(
                            "Регион вне зоны обслуживания"
                            + (f": {facts['region_found']}" if facts["region_found"] else "")
                        ),
                        matched_skills=llm_result.matched_skills,
                        missing_skills=llm_result.missing_skills,
                        draft_reply=None,
                        needs_review=True,
                        review_reason=(
                            "Заявка из региона вне зоны обслуживания"
                            + (f" ({facts['region_found']})" if facts["region_found"] else "")
                            + " — решает человек: доставка и документы"
                        ),
                    ),
                    applied_rules=applied,
                    deterministic_score=deterministic.score,
                )
            limit = facts["deferment_limit_days"]
            days = facts["deferment_days"]
            if limit is not None and days is not None and days > limit:
                applied.append("deferment_over_limit")
                return self._Decision(
                    result=AnalysisResult(
                        match_score=None,
                        recommendation=Recommendation.REVIEW,
                        reason=f"Отсрочка {days} дн. больше лимита {limit} дн.",
                        matched_skills=llm_result.matched_skills,
                        missing_skills=llm_result.missing_skills,
                        draft_reply=None,
                        needs_review=True,
                        review_reason=(
                            f"Клиент просит отсрочку {days} дн. при лимите {limit} дн. — "
                            "условия оплаты решает человек"
                        ),
                    ),
                    applied_rules=applied,
                    deterministic_score=deterministic.score,
                )
            big = facts["large_order_rub"]
            total = facts["order_total_rub"]
            if big and total is not None and total >= float(big):
                applied.append("large_order_needs_human")
                return self._Decision(
                    result=AnalysisResult(
                        match_score=None,
                        recommendation=Recommendation.REVIEW,
                        reason=(
                            f"Крупная заявка: {total:.0f} ₽ при пороге {float(big):.0f} ₽"
                        ),
                        matched_skills=llm_result.matched_skills,
                        missing_skills=llm_result.missing_skills,
                        draft_reply=None,
                        needs_review=True,
                        review_reason="Крупная сумма — решает человек: наличие, срок, скидка",
                    ),
                    applied_rules=applied,
                    deterministic_score=deterministic.score,
                )

        # Правило 2 (ТЗ §14.3): соответствие профилю определить не удалось.
        if not deterministic.is_determined:
            applied.append("matching_undetermined")
            return self._Decision(
                result=AnalysisResult(
                    match_score=None,
                    recommendation=Recommendation.REVIEW,
                    reason=deterministic.reason or "Не удалось определить соответствие профилю",
                    matched_skills=deterministic.matched_skills,
                    missing_skills=deterministic.missing_skills,
                    draft_reply=None,
                    needs_review=True,
                    review_reason="Не удалось определить соответствие профилю исполнителя",
                ),
                applied_rules=applied,
                deterministic_score=None,
            )

        result = llm_result
        applied.append("llm_result_accepted")

        # Правило 3: модель сама попросила проверку --- сохраняем её решение.
        if result.needs_review:
            applied.append("llm_requested_review")
            return self._Decision(
                result=result, applied_rules=applied, deterministic_score=deterministic.score
            )

        # Правило 4: рекомендация apply требует готового безопасного отклика (ТЗ §14.4).
        if result.recommendation is Recommendation.APPLY:
            draft = (result.draft_reply or "").strip()
            if len(draft) < self.settings.min_draft_reply_chars:
                applied.append("draft_reply_missing_or_too_short")
                return self._Decision(
                    result=AnalysisResult(
                        match_score=result.match_score,
                        recommendation=Recommendation.REVIEW,
                        reason=result.reason,
                        matched_skills=result.matched_skills,
                        missing_skills=result.missing_skills,
                        draft_reply=None,
                        needs_review=True,
                        review_reason=(
                            "Недостаточно информации для безопасной генерации отклика "
                            "(черновик пуст или слишком короткий)"
                        ),
                    ),
                    applied_rules=applied,
                    deterministic_score=deterministic.score,
                )

        # Правило 5: уверенность ниже порога доверия.
        # Исключение: если независимый расчёт по профилю тоже ниже порога и модель
        # рекомендует пропустить --- это уверенный отказ ("не наш заказ"), а не сомнение.
        confidently_irrelevant = (
            deterministic.score is not None
            and deterministic.score < self.settings.match_score_review_threshold
            and result.recommendation is Recommendation.SKIP
        )
        if (
            result.match_score is not None
            and result.match_score < self.settings.match_score_review_threshold
            and not confidently_irrelevant
        ):
            applied.append("score_below_review_threshold")
            return self._Decision(
                result=AnalysisResult(
                    match_score=result.match_score,
                    recommendation=Recommendation.REVIEW,
                    reason=result.reason,
                    matched_skills=result.matched_skills,
                    missing_skills=result.missing_skills,
                    draft_reply=None,
                    needs_review=True,
                    review_reason=(
                        "Низкая уверенность модели (score "
                        f"{result.match_score:.2f} < {self.settings.match_score_review_threshold:.2f})"
                    ),
                ),
                applied_rules=applied,
                deterministic_score=deterministic.score,
            )

        # Правило 6: расхождение мнения модели и детерминированного расчёта.
        if result.match_score is not None:
            delta = abs(result.match_score - deterministic.score)
            if delta > self.settings.llm_score_crosscheck_delta:
                applied.append("score_mismatch_with_deterministic_matching")
                return self._Decision(
                    result=AnalysisResult(
                        match_score=None,
                        recommendation=Recommendation.REVIEW,
                        reason=result.reason,
                        matched_skills=result.matched_skills,
                        missing_skills=result.missing_skills,
                        draft_reply=None,
                        needs_review=True,
                        review_reason=(
                            "Оценка модели расходится с расчётом по профилю "
                            f"({result.match_score:.2f} против {deterministic.score:.2f})"
                        ),
                    ),
                    applied_rules=applied,
                    deterministic_score=deterministic.score,
                )

        return self._Decision(
            result=result, applied_rules=applied, deterministic_score=deterministic.score
        )

    # ------------------------------------------------------------------ #
    # Ошибки LLM (ТЗ §14.2, §14.5, §29.3)
    # ------------------------------------------------------------------ #
    def _handle_llm_error(
        self,
        order: Order,
        profile,
        exc: LLMError,
        timer,
        audit_input: dict,
        prompt_version: str,
        attempts: int = 1,
    ) -> AnalyzeOutcome:
        if isinstance(exc, (LLMUnavailableError, LLMTimeoutError)):
            # Инфраструктурная ошибка: заказ уходит в analysis_failed, а не в «разобран».
            # Отдельный статус нужен, чтобы заявка не выпадала из потока навсегда:
            # агент берёт «нет валидного анализа ИЛИ последний анализ с ошибкой».
            reason = (
                f"Ошибка LLM: {exc}"
                if not isinstance(exc, LLMTimeoutError)
                else f"LLM timeout: {exc}"
            )
            status = AuditStatus.ERROR.value
            order_status = OrderStatus.ANALYSIS_FAILED.value
        elif isinstance(exc, LLMInvalidResponseError):
            # Модель ответила, но мусором: результат невалиден, отдаём человеку (ТЗ §29.3).
            reason = f"Модель вернула невалидный JSON: {exc}"
            status = AuditStatus.REVIEW.value
            order_status = OrderStatus.NEEDS_REVIEW.value
        else:
            reason = f"Ошибка LLM: {exc}"
            status = AuditStatus.ERROR.value
            order_status = OrderStatus.ANALYSIS_FAILED.value

        # Судьба заявки — по классу ошибки, а не по типу исключения: 400/401/403/422
        # повтор не исправит (человеку), 429/5xx/таймаут — исправит (в очередь).
        verdict = classify(exc)
        retry_allowed = verdict == RETRY_LATER
        if retry_allowed is False and order_status == OrderStatus.ANALYSIS_FAILED.value:
            # Заявка, которую нельзя повторить, не должна попасть в фильтр «разобрать»:
            # иначе очередь будет вечно гонять заведомо мёртвый вызов.
            order_status = OrderStatus.NEEDS_REVIEW.value
            status = AuditStatus.REVIEW.value
        call = self._log_llm_call(verdict if verdict in (RETRY_LATER, NEEDS_HUMAN) else "error", timer)

        result = AnalysisResult.review_fallback(reason, "Результат ИИ недоступен")
        analysis = self._persist(
            order=order,
            profile_id=profile.id,
            result=result,
            raw_output=self._raw_output(),
            prompt_version=prompt_version,
            error=str(exc),
        )
        order_after = self.orders.update_status(order.id, order_status, needs_review=True) or order
        self.audit.record(
            ACTION_ANALYZE,
            input_payload={**audit_input, "attempts": attempts},
            output_payload={
                "analysis_id": analysis.id,
                "needs_review": True,
                "review_reason": reason,
                "retry_allowed": retry_allowed,
                "provider_attempts": getattr(self.llm, "last_attempts", None),
                "llm_request_id": call["request_id"],
                "tokens_in": call["tokens_in"],
                "tokens_out": call["tokens_out"],
                "cost_rub": call["cost_rub"],
                "price_in_rub_per_1m": call["price_in_rub_per_1m"],
                "price_out_rub_per_1m": call["price_out_rub_per_1m"],
            },
            status=status,
            error=str(exc),
            duration_ms=timer.duration_ms,
            order_id=order.id,
        )
        self._commit()
        logger.warning("analyze_order #%s упал: %s", order.id, exc)
        return AnalyzeOutcome(
            analysis=analysis,
            result=result,
            order=order_after,
            duration_ms=timer.duration_ms,
            provider=getattr(self.llm, "name", "unknown"),
            model=getattr(self.llm, "model", "unknown"),
            audit_status=status,
        )

    # ------------------------------------------------------------------ #
    # Внутреннее
    # ------------------------------------------------------------------ #
    def _log_llm_call(self, status: str, timer) -> dict:
        """Одна строка журнала на вызов: request_id, model, duration_ms, status, cost_rub.

        Стоимость живёт здесь же, а не только в отчёте: без неё «сколько стоил прогон»
        считается отдельным скриптом снаружи, и в базе этого числа нет.
        """
        usage = getattr(self.llm, "last_usage", None) or {}
        price_in, price_out = call_prices(self.settings)
        return log_call(
            model=getattr(self.llm, "model", None),
            duration_ms=timer.duration_ms,
            status=status,
            cost=call_cost(usage, self.settings),
            tokens_in=usage.get("tokens_in"),
            tokens_out=usage.get("tokens_out"),
            attempts=getattr(self.llm, "last_attempts", None),
            price_in_rub_per_1m=price_in,
            price_out_rub_per_1m=price_out,
        )

    def _raw_output(self) -> str | None:
        raw = getattr(self.llm, "last_raw_output", None)
        if raw is None:
            return None
        return truncate_raw(raw)

    def _persist(
        self,
        *,
        order: Order,
        profile_id: int,
        result: AnalysisResult,
        raw_output: str | None,
        prompt_version: str,
        error: str | None = None,
    ) -> Analysis:
        return self.analyses.add(
            Analysis(
                order_id=order.id,
                profile_id=profile_id,
                match_score=result.match_score,
                recommendation=result.recommendation.value,
                reason=result.reason,
                matched_skills=result.matched_skills,
                missing_skills=result.missing_skills,
                draft_reply=result.draft_reply,
                needs_review=result.needs_review,
                review_reason=result.review_reason,
                review_status=(ReviewStatus.PENDING.value if result.needs_review else None),
                raw_output=raw_output,
                model=getattr(self.llm, "model", None),
                prompt_version=prompt_version,
                error=error,
            )
        )

    def _update_order_status(self, order: Order, result: AnalysisResult) -> Order:
        if result.needs_review:
            status = OrderStatus.NEEDS_REVIEW.value
        elif (
            result.recommendation is Recommendation.APPLY
            or result.recommendation is Recommendation.SKIP
        ):
            status = OrderStatus.ANALYZED.value
        else:
            status = OrderStatus.NEEDS_REVIEW.value
        return (
            self.orders.update_status(order.id, status, needs_review=result.needs_review) or order
        )

    def _finish_attempts(self, order_id: int) -> None:
        """Успешный разбор обнуляет счётчик попыток: «зациклилась» — это про неудачи."""
        reset = getattr(self.orders, "reset_analysis_attempts", None)
        if reset is not None:
            reset(order_id)


def audit_input_json(order_id: int, profile_id: int | None, prompt_version: str) -> str:
    """Утилита для тестов/логов: как выглядит вход аудита."""
    return json.dumps(
        {"order_id": order_id, "profile_id": profile_id, "prompt_version": prompt_version},
        ensure_ascii=False,
    )
