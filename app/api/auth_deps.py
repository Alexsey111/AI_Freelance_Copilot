"""Зависимости доступа: кто пришёл и что ему можно.

Аутентификация выполняется в middleware (один раз на запрос, до роутов), здесь только
читаем результат и проверяем роль. Так у каждого обработчика нет соблазна «забыть
проверить токен»: без middleware запрос до роутов не доходит вовсе.
"""

from __future__ import annotations

from fastapi import HTTPException, Request

from app.domain.actor import ROLE_LABELS, Principal, role_at_least


def get_principal(request: Request) -> Principal:
    principal: Principal | None = getattr(request.state, "principal", None)
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail="Требуется вход",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def require_role(minimum: str):
    """Фабрика зависимостей: `Depends(require_role("admin"))`."""

    def dependency(request: Request) -> Principal:
        principal = get_principal(request)
        if not role_at_least(principal.role, minimum):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Недостаточно прав: нужен {ROLE_LABELS.get(minimum, minimum)}, "
                    f"у вас {ROLE_LABELS.get(principal.role, principal.role)}"
                ),
            )
        return principal

    return dependency


require_admin = require_role("admin")
require_manager = require_role("manager")
