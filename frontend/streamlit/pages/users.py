"""Экран «Пользователи»: кто имеет доступ и что ему можно (этап 1).

Страница видна всем вошедшим, но данные отдаёт только администратору: наблюдатель
получает 403 и видит объяснение, а не пустую таблицу.
"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ui import api_guard, current_user, get_client  # noqa: E402

ROLE_LABELS = {"admin": "администратор", "manager": "менеджер", "viewer": "наблюдатель"}

st.title("Пользователи и доступ")
st.caption(
    "Наблюдатель только смотрит; менеджер разбирает заказы и отправляет отклики; "
    "администратор управляет людьми, ключами и правилами."
)

me = current_user() or {}
if me.get("role") != "admin":
    st.warning("Раздел доступен только администратору. Обратитесь к владельцу системы.")
    st.stop()

client = get_client()


def refresh() -> None:
    st.rerun()


# --- люди ---
st.subheader("Люди")
users = api_guard(client.list_users) or []
if users:
    st.dataframe(
        [
            {
                "id": user["id"],
                "логин": user["username"],
                "имя": user.get("display_name") or "",
                "роль": ROLE_LABELS.get(user["role"], user["role"]),
                "доступ": "открыт" if user["is_active"] else "закрыт",
                "последний вход": (user.get("last_login_at") or "—")[:19],
            }
            for user in users
        ],
        hide_index=True,
        use_container_width=True,
    )

with st.expander("Завести пользователя", expanded=not users):
    with st.form("create-user"):
        username = st.text_input("Логин (латиница, без пробелов)")
        display_name = st.text_input("Имя для интерфейса")
        role = st.selectbox(
            "Роль",
            options=["viewer", "manager", "admin"],
            format_func=lambda value: ROLE_LABELS[value],
            index=0,
        )
        password = st.text_input(
            "Пароль", type="password", help="Пусто — система выдаст пароль и покажет один раз"
        )
        created = st.form_submit_button("Создать", type="primary")
    if created:
        payload: dict = {
            "username": username.strip(),
            "display_name": display_name.strip(),
            "role": role,
        }
        if password.strip():
            payload["password"] = password.strip()
        result = api_guard(client.create_user, payload)
        if result:
            issued = result.get("generated_password")
            st.success(f"Пользователь {result['user']['username']} создан.")
            if issued:
                st.code(issued, language=None)
                st.caption("Пароль показывается один раз: передайте его человеку и забудьте.")
            refresh()

st.divider()
st.subheader("Изменить доступ")
if users:
    with st.form("update-user"):
        target = st.selectbox(
            "Пользователь",
            options=[user["id"] for user in users],
            format_func=lambda user_id: next(
                f"{u['username']} ({ROLE_LABELS.get(u['role'], u['role'])})"
                for u in users
                if u["id"] == user_id
            ),
        )
        new_role = st.selectbox(
            "Новая роль",
            options=["viewer", "manager", "admin"],
            format_func=lambda value: ROLE_LABELS[value],
        )
        active = st.checkbox("Доступ открыт", value=True)
        apply = st.form_submit_button("Применить")
    if apply and api_guard(
        client.update_user, target, {"role": new_role, "is_active": active}
    ):
        st.success("Сохранено. Если доступ закрыт — сессии этого человека уже отозваны.")
        refresh()

    with st.form("reset-password"):
        target_reset = st.selectbox(
            "Сбросить пароль",
            options=[user["id"] for user in users],
            format_func=lambda user_id: next(
                u["username"] for u in users if u["id"] == user_id
            ),
            key="reset-target",
        )
        reset = st.form_submit_button("Сбросить")
    if reset:
        result = api_guard(client.reset_password, target_reset, None)
        if result:
            st.success(
                f"Пароль изменён, отозвано сессий: {result['revoked_sessions']}. "
                "Новый пароль ниже — показывается один раз."
            )
            if result.get("generated_password"):
                st.code(result["generated_password"], language=None)

st.divider()
st.subheader("Ключи машин")
st.caption("Агент, n8n и локальное окно ходят по ключу, а не под логином человека.")
keys = api_guard(client.list_api_keys) or []
if keys:
    st.dataframe(
        [
            {
                "id": key["id"],
                "имя": key["name"],
                "роль": ROLE_LABELS.get(key["role"], key["role"]),
                "статус": "активен" if key["is_active"] else "отозван",
                "последний вызов": (key.get("last_used_at") or "—")[:19],
            }
            for key in keys
        ],
        hide_index=True,
        use_container_width=True,
    )

with st.form("create-key"):
    key_name = st.text_input("Имя ключа (например agent-local)")
    key_role = st.selectbox(
        "Роль ключа",
        options=["manager", "viewer", "admin"],
        format_func=lambda value: ROLE_LABELS[value],
        index=0,
    )
    create_key = st.form_submit_button("Выдать ключ")
if create_key:
    result = api_guard(client.create_api_key, key_name.strip(), key_role)
    if result:
        st.success("Ключ создан. Скопируйте: второй раз он не покажется.")
        st.code(result["api_key"], language=None)
        st.caption(
            "Положите его в переменную окружения ORDERS_API_KEY (агент) "
            "или в поле api_key файла data/settings.json."
        )
        refresh()

active_keys = [key for key in keys if key["is_active"]]
if active_keys:
    with st.form("revoke-key"):
        key_id = st.selectbox(
            "Отозвать ключ",
            options=[key["id"] for key in active_keys],
            format_func=lambda value: next(k["name"] for k in active_keys if k["id"] == value),
        )
        revoke = st.form_submit_button("Отозвать")
    if revoke and api_guard(client.revoke_api_key, key_id):
        st.success("Ключ отозван: следующий вызов с ним получит 401.")
        refresh()
