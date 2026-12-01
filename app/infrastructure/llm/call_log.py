"""Совместимый фасад: журнал вызова и стоимость живут в домене.

Строка журнала (`request_id`, `model`, `duration_ms`, `status`, `cost_rub`) и расчёт
стоимости — правило домена: без них нельзя ответить «сколько стоил прогон». Реализация —
`app.domain.llm_contract`; здесь только реэкспорт для адаптеров и тестов.
"""

from app.domain.llm_contract import (  # noqa: F401
    call_cost,
    call_prices,
    current_request_id,
    log_call,
    new_request_id,
)
