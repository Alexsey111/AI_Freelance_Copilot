"""Репозиторий заказов. Работает с доменными объектами Order, наружу SQL не протекает."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.domain.models.analysis import Recommendation
from app.domain.models.order import Order, OrderStatus
from app.infrastructure.database.models import AnalysisModel, OrderModel, utcnow


def _to_domain(model: OrderModel) -> Order:
    return Order(
        id=model.id,
        external_id=model.external_id,
        source=model.source,
        title=model.title,
        description=model.description or "",
        budget_min=model.budget_min,
        budget_max=model.budget_max,
        currency=model.currency,
        url=model.url,
        client_name=model.client_name,
        status=model.status,
        needs_review=bool(model.needs_review),
        raw_input=model.raw_input,
        attributes=dict(model.attributes or {}),
        created_at=model.created_at,
        updated_at=model.updated_at,
        published_at=model.published_at,
        queued_at=model.queued_at,
        views=model.views,
        responses=model.responses,
        estimated_hours=model.estimated_hours,
        accepted_at=model.accepted_at,
        deadline_at=model.deadline_at,
        analysis_attempts=int(model.analysis_attempts or 0),
    )


class OrderRepository:
    """CRUD и выборки по заказам."""

    def __init__(self, session: Session) -> None:
        self.session = session

    # --- запись ---
    def add(self, order: Order, raw_input: dict | None = None) -> Order:
        return self.add_idempotent(order, raw_input=raw_input)[0]

    def add_idempotent(
        self, order: Order, raw_input: dict | None = None
    ) -> tuple[Order, bool]:
        """Вставляет заявку; повтор по (source, external_id) возвращает существующую.

        Проверка «до вставки» в сервисе остаётся, но она не защищает от гонки: два
        одновременных POST проходят её оба. Настоящая защита — UNIQUE-индекс, а вставка
        идёт одним оператором `INSERT ... ON CONFLICT DO NOTHING`: без исключения и без
        отката всей транзакции запроса (savepoint в pysqlite ненадёжен). Возвращаем флаг
        `created`, чтобы аудит не врал «создано», когда это был повтор.
        """
        values = dict(
            external_id=order.external_id,
            source=order.source,
            title=order.title,
            description=order.description,
            budget_min=order.budget_min,
            budget_max=order.budget_max,
            currency=order.currency,
            url=order.url,
            client_name=order.client_name,
            status=order.status or OrderStatus.NEW.value,
            needs_review=bool(order.needs_review),
            raw_input=raw_input if raw_input is not None else order.raw_input,
            attributes=dict(order.attributes or {}),
            published_at=order.published_at,
            views=order.views,
            responses=order.responses,
            estimated_hours=order.estimated_hours,
            accepted_at=order.accepted_at,
            deadline_at=order.deadline_at,
            # Заказ, который сразу требует проверки, встаёт в очередь в момент создания:
            # иначе «висит дольше суток» будет считаться не с того момента.
            queued_at=utcnow() if order.needs_review else None,
        )
        if self._dialect_name() == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = (
                sqlite_insert(OrderModel)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["source", "external_id"])
                .returning(OrderModel.id)
            )
            new_id = self.session.execute(stmt).scalar_one_or_none()
            if new_id is None:
                existing = (
                    self.find_by_external(order.source, order.external_id)
                    if order.external_id
                    else None
                )
                if existing is None:  # конфликт не по бизнес-ключу — это настоящая ошибка
                    raise RuntimeError(
                        "Вставка заявки отклонена, но дубль по (source, external_id) не найден"
                    )
                return existing, False
            model = self.session.get(OrderModel, new_id)
            self.session.refresh(model)
            return _to_domain(model), True

        # Не-SQLite (PostgreSQL на будущее): обычная вставка, гонку ловит UNIQUE.
        model = OrderModel(**values)
        self.session.add(model)
        try:
            self.session.flush()
        except IntegrityError:
            self.session.rollback()
            existing = (
                self.find_by_external(order.source, order.external_id)
                if order.external_id
                else None
            )
            if existing is None:
                raise
            return existing, False
        self.session.refresh(model)
        return _to_domain(model), True

    def _dialect_name(self) -> str:
        bind = self.session.get_bind()
        return getattr(getattr(bind, "dialect", None), "name", "") or ""

    def save(self, order: Order) -> Order:
        """Обновляет изменяемые поля заказа, не трогая статус и решение человека.

        Нужен парсерам: число откликов и просмотров на площадке меняется каждый час, а
        приёмка заказа — наше решение, и источник не должен её переписывать.
        """
        model = self.session.get(OrderModel, order.id) if order.id is not None else None
        if model is None:
            return self.add(order)
        for name in ("title", "description", "budget_min", "budget_max", "url", "client_name"):
            setattr(model, name, getattr(order, name))
        model.views = order.views
        model.responses = order.responses
        if order.published_at is not None:
            model.published_at = order.published_at
        model.updated_at = utcnow()
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)

    def mark_analysis_started(self, order_id: int) -> int:
        """Статус `analyzing` + счётчик попыток. Возвращает номер попытки.

        Вызывается до await на модели: транзакция закрывается в сервисе сразу после,
        поэтому второй писатель не ждёт весь вызов, а упавший процесс оставляет след
        «пытались разобрать», а не «заявка новая».
        """
        model = self.session.get(OrderModel, order_id)
        if model is None:
            return 0
        model.status = OrderStatus.ANALYZING.value
        model.analysis_attempts = int(model.analysis_attempts or 0) + 1
        model.updated_at = utcnow()
        self.session.flush()
        return model.analysis_attempts

    def reset_analysis_attempts(self, order_id: int) -> None:
        model = self.session.get(OrderModel, order_id)
        if model is None:
            return
        model.analysis_attempts = 0
        self.session.flush()

    def update_status(
        self, order_id: int, status: str, *, needs_review: bool | None = None
    ) -> Order | None:
        model = self.session.get(OrderModel, order_id)
        if model is None:
            return None
        model.status = status
        if needs_review is not None:
            self._sync_queue(model, needs_review)
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)

    def set_needs_review(self, order_id: int, value: bool) -> Order | None:
        model = self.session.get(OrderModel, order_id)
        if model is None:
            return None
        self._sync_queue(model, value)
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)

    @staticmethod
    def _sync_queue(model: OrderModel, needs_review: bool) -> None:
        """Очередь ведётся вместе с флагом: это одно состояние, а не два.

        Поставили в проверку — запомнили момент (если ещё не записан). Сняли с проверки —
        очередь закрыта. Иначе «сколько висит» считается не с того момента, и цифра
        в отчёте врёт в обе стороны.
        """
        model.needs_review = needs_review
        if needs_review:
            if model.queued_at is None:
                model.queued_at = utcnow()
        else:
            model.queued_at = None

    def find_by_external(self, source: str, external_id: str) -> Order | None:
        stmt = select(OrderModel).where(
            OrderModel.source == source, OrderModel.external_id == external_id
        )
        model = self.session.execute(stmt).scalars().first()
        return _to_domain(model) if model else None

    # --- чтение ---
    def get(self, order_id: int) -> Order | None:
        model = self.session.get(OrderModel, order_id)
        return _to_domain(model) if model else None

    def find_by_external_id(self, source: str, external_id: str) -> Order | None:
        """Заявка по ключу канала: на нём держится идемпотентность приёма писем и формы."""
        if not external_id:
            return None
        model = self.session.execute(
            select(OrderModel).where(
                OrderModel.source == source, OrderModel.external_id == external_id
            )
        ).scalars().first()
        return _to_domain(model) if model else None

    def update_content(self, order_id: int, *, description: str, attributes: dict) -> Order | None:
        """Дописать тело ветки и опись вложений. Статус и решение не трогаем."""
        model = self.session.get(OrderModel, order_id)
        if model is None:
            return None
        model.description = description
        model.attributes = dict(attributes or {})
        self.session.flush()
        self.session.refresh(model)
        return _to_domain(model)

    def find_duplicate(self, order: Order, hours: int) -> int | None:
        """Номер более раннего обращения того же клиента с той же темой внутри окна.

        Правило домена входящих заявок: повтор — это одно обращение, а не два. Сравнение
        по теме и клиенту, без нечёткого поиска: «счёт за март» и «повторно: счёт за март»
        — один вопрос, а «счёт за март» и «счёт за апрель» — разные.
        """
        if hours <= 0:
            return None
        since = utcnow() - timedelta(hours=hours)
        from app.domain.pack_rules import normalize_title

        title = normalize_title(order.title or "")
        if not title:
            return None
        client = (order.client_name or (order.attributes or {}).get("client") or "").strip().lower()
        query = (
            select(OrderModel.id, OrderModel.title, OrderModel.client_name, OrderModel.attributes)
            .where(OrderModel.created_at >= since)
            .where(OrderModel.id != (order.id or 0))
            .order_by(OrderModel.id.asc())
        )
        for row in self.session.execute(query):
            other_title = normalize_title(row.title or "")
            extra = getattr(row, "attributes", None) or {}
            other_client = (row.client_name or (extra.get("client") or "")).strip().lower()
            if other_title == title and (client == "" or client == other_client):
                return int(row.id)
        return None

    def approved(self) -> list[Order]:
        """Заявки в работе: по ним считается загрузка недели (ТЗ §26)."""
        models = (
            self.session.execute(
                select(OrderModel).where(OrderModel.status == OrderStatus.APPROVED.value)
            )
            .scalars()
            .all()
        )
        return [_to_domain(model) for model in models]

    def list(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        source: str | None = None,
        sources: list[str] | None = None,
        needs_review: bool | None = None,
        recommendation: str | None = None,
        search: str | None = None,
    ) -> tuple[list[Order], int]:
        """Витрина заказов (ТЗ §10, §23) с пагинацией и фильтрами."""
        stmt = select(OrderModel)
        if status:
            stmt = stmt.where(OrderModel.status == status)
        if source:
            stmt = stmt.where(OrderModel.source == source)
        if sources:
            # Площадки приходят ключами справочника, а в заказах лежат написания парсеров:
            # фильтр идёт по списку написаний, иначе «fl.ru» и «flru» — разные площадки.
            stmt = stmt.where(OrderModel.source.in_(sources))
        if needs_review is not None:
            stmt = stmt.where(OrderModel.needs_review.is_(bool(needs_review)))
        if search:
            pattern = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(OrderModel.title.ilike(pattern), OrderModel.description.ilike(pattern))
            )
        if recommendation:
            latest = (
                select(
                    AnalysisModel.order_id,
                    func.max(AnalysisModel.id).label("last_id"),
                )
                .group_by(AnalysisModel.order_id)
                .subquery()
            )
            stmt = stmt.join(latest, latest.c.order_id == OrderModel.id).join(
                AnalysisModel, AnalysisModel.id == latest.c.last_id
            ).where(AnalysisModel.recommendation == recommendation)

        total = int(
            self.session.execute(
                select(func.count()).select_from(stmt.order_by(None).subquery())
            ).scalar_one()
        )
        stmt = (
            stmt.order_by(OrderModel.created_at.desc(), OrderModel.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .options(selectinload(OrderModel.analyses))
        )
        models = self.session.execute(stmt).scalars().unique().all()
        return [_to_domain(model) for model in models], total

    def latest_analyses(self, order_ids: list[int]) -> dict[int, AnalysisModel]:
        """Последний анализ по каждому заказу --- для витрины (match score, review)."""
        if not order_ids:
            return {}
        latest = (
            select(
                AnalysisModel.order_id,
                func.max(AnalysisModel.id).label("last_id"),
            )
            .where(AnalysisModel.order_id.in_(order_ids))
            .group_by(AnalysisModel.order_id)
            .subquery()
        )
        stmt = select(AnalysisModel).join(latest, AnalysisModel.id == latest.c.last_id)
        return {model.order_id: model for model in self.session.execute(stmt).scalars().all()}

    # --- метрики (ТЗ §34) ---
    def count_by_status(self) -> dict[str, int]:
        stmt = select(OrderModel.status, func.count()).group_by(OrderModel.status)
        return {status: int(count) for status, count in self.session.execute(stmt).all()}

    def count_recommended(self) -> int:
        latest = (
            select(
                AnalysisModel.order_id,
                func.max(AnalysisModel.id).label("last_id"),
            )
            .group_by(AnalysisModel.order_id)
            .subquery()
        )
        stmt = select(func.count()).select_from(
            select(AnalysisModel.id)
            .join(latest, AnalysisModel.id == latest.c.last_id)
            .where(AnalysisModel.recommendation == Recommendation.APPLY.value)
            .subquery()
        )
        return int(self.session.execute(stmt).scalar_one())

    def count_all(self) -> int:
        return int(self.session.execute(select(func.count()).select_from(OrderModel)).scalar_one())
