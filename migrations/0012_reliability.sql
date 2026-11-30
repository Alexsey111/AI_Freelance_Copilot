-- 0012: надёжность записи (этап 0 плана продукта).
--
-- Вопрос, на который отвечает миграция: «может ли повтор из того же источника
-- создать вторую заявку и списать деньги дважды, и видно ли, что разбор падал?»
--
-- 1. UNIQUE(source, external_id) — бизнес-ключ заявки; NULL-ы в SQLite считаются
--    разными значениями, поэтому ручные заявки без external_id не схлопываются.
-- 2. analysis_attempts — счётчик запусков разбора: 0 — не разбирали.
-- 3. UNIQUE(order_id, platform, date(sent_at)) по откликам: повторный ответ в тот же
--    день — исправление первого, а не второй платный факт.
--
-- Дубликаты, накопленные до миграции, сначала сливаются в самую раннюю строку:
-- иначе UNIQUE не создастся. Анализы и отклики дублей переносятся на «старшего»,
-- чтобы история решений не пропала.

CREATE TEMP TABLE IF NOT EXISTS _dup_orders AS
SELECT dup.id AS dup_id, keeper.keeper_id AS keeper_id
FROM orders AS dup
JOIN (
    SELECT source, external_id, MIN(id) AS keeper_id
    FROM orders
    WHERE external_id IS NOT NULL
    GROUP BY source, external_id
) AS keeper
  ON keeper.source = dup.source
 AND keeper.external_id = dup.external_id
WHERE dup.id <> keeper.keeper_id;

UPDATE analyses
SET order_id = (SELECT keeper_id FROM _dup_orders WHERE dup_id = analyses.order_id)
WHERE order_id IN (SELECT dup_id FROM _dup_orders);

UPDATE responses
SET order_id = (SELECT keeper_id FROM _dup_orders WHERE dup_id = responses.order_id)
WHERE order_id IN (SELECT dup_id FROM _dup_orders);

DELETE FROM orders WHERE id IN (SELECT dup_id FROM _dup_orders);

DROP TABLE IF EXISTS _dup_orders;

-- Отклики-дубли (один заказ, площадка и день): оставляем первый, остальные — исправления.
DELETE FROM responses
WHERE id NOT IN (SELECT MIN(id) FROM responses GROUP BY order_id, platform, date(sent_at));

DROP INDEX IF EXISTS ix_orders_source_external;

CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_source_external ON orders (source, external_id);

ALTER TABLE orders ADD COLUMN analysis_attempts INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS ux_responses_order_platform_day
    ON responses (order_id, platform, date(sent_at));
