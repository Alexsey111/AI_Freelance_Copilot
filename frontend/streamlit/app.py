"""AI Freelance Copilot --- веб-панель (Streamlit, ТЗ §4, §23---§26).

Запуск: streamlit run frontend/streamlit/app.py
Требует работающий backend: uvicorn app.main:app --port 8000
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ui import current_user, get_client  # noqa: E402  (импорт после правки sys.path)

st.set_page_config(
    page_title="AI Freelance Copilot",
    page_icon="🤖",
    layout="wide",
    initial_sidebar_state="expanded",
)

PAGES_DIR = Path(__file__).resolve().parent / "pages"


def demo_access_token() -> str:
    """Токен для демо-стенда (съёмка, показ у заказчика, киоск).

    Зачем: у стенда нет человека, который введёт пароль. Панель берёт заранее выданный токен
    из `PANEL_DEMO_TOKEN` и работает от имени этого пользователя. Это не «обход входа»:
    токен выдаётся обычным `POST /auth/login` и действует столько же, сколько обычная сессия.

    Защита от случайного включения на живом контуре: при `APP_ENV=production` переменная
    игнорируется — иначе один `.env`, скопированный на сервер заказчика, открыл бы панель всем.
    """
    # Файл важнее переменной: стенд переписывает его после перезапуска backend, а
    # переменная окружения живёт с момента старта процесса и к тому времени просрочена.
    token = ""
    token_file = (os.getenv("PANEL_DEMO_TOKEN_FILE") or "").strip()
    if not token_file:
        # Стенд кладёт токен рядом с данными: так демо работает без переменных окружения,
        # и после перезапуска backend панель берёт свежий токен сама.
        default_file = Path(__file__).resolve().parent.parent.parent / "data" / "panel-demo-token.txt"
        if default_file.exists():
            token_file = str(default_file)
    if token_file:
        with contextlib.suppress(OSError):
            token = Path(token_file).read_text(encoding="utf-8").strip()
    token = token or (os.getenv("PANEL_DEMO_TOKEN") or "").strip()
    if not token:
        return ""
    if (os.getenv("APP_ENV") or "").strip().lower() == "production":
        return ""
    return token


DEMO_TOKEN = demo_access_token()
if DEMO_TOKEN:
    current = st.session_state.get("auth_token")
    if not current or current != DEMO_TOKEN:
        st.session_state["auth_token"] = DEMO_TOKEN
        with contextlib.suppress(Exception):
            st.session_state["auth_user"] = get_client(token=DEMO_TOKEN).me()


def login_screen() -> None:
    """Вход: без токена панель не показывает ни одной страницы.

    Пароль администратора при первом запуске — в data/first-admin-password.txt
    (сервер пишет его один раз). Сброс — `python -m app.cli user reset --username admin`.
    """
    st.title("AI Freelance Copilot")
    st.caption("Вход в панель")
    client = get_client(token="")
    with st.form("login"):
        username = st.text_input("Логин")
        password = st.text_input("Пароль", type="password")
        submitted = st.form_submit_button("Войти", type="primary")
    if submitted:
        try:
            issued = client.login(username.strip(), password)
        except Exception as exc:  # noqa: BLE001 - показываем текст сервера как есть
            st.error(str(exc))
            return
        st.session_state["auth_token"] = issued["access_token"]
        st.session_state["auth_user"] = issued["user"]
        st.rerun()
    st.info(
        "Первый вход: пользователь admin, пароль — в файле data/first-admin-password.txt "
        "рядом с базой (сервер создаёт его при первом запуске)."
    )


# Навигация объявляется всегда, до проверки входа: иначе Streamlit показывает в боковой
# панели имена файлов из pages/ (включая закрытые) и создаёт ощущение поломки. Сами страницы
# до входа не выполняются — ниже стоит st.stop().
nav_pages = [
    st.Page(PAGES_DIR / "overview.py", title="Обзор", icon=":material/dashboard:", default=True),
    st.Page(PAGES_DIR / "orders.py", title="Заказы", icon=":material/list:"),
    st.Page(PAGES_DIR / "order_detail.py", title="Карточка заказа", icon=":material/description:"),
    st.Page(PAGES_DIR / "review.py", title="Требуют проверки", icon=":material/warning:"),
    st.Page(PAGES_DIR / "audit.py", title="Аудит и ошибки", icon=":material/history:"),
    st.Page(PAGES_DIR / "metrics.py", title="Метрики и экономика", icon=":material/insights:"),
    st.Page(PAGES_DIR / "reports.py", title="Отчёты", icon=":material/table_view:"),
]
# Пользователь не должен рушить объявление навигации: без ответа API это просто «не админ».
_role = None
with contextlib.suppress(Exception):
    _role = (current_user() or {}).get("role")
if _role == "admin":
    nav_pages.append(st.Page(PAGES_DIR / "users.py", title="Пользователи", icon=":material/group:"))

navigation = st.navigation(nav_pages)

if not st.session_state.get("auth_token"):
    login_screen()
    st.stop()

with st.sidebar:
    st.caption("AI Freelance Copilot · MVP")
    if DEMO_TOKEN and st.session_state.get("auth_token") == DEMO_TOKEN:
        st.caption("демо-доступ: панель открыта по PANEL_DEMO_TOKEN (только не в production)")
    client = get_client()
    user = current_user() or {}
    role_labels = {"admin": "администратор", "manager": "менеджер", "viewer": "наблюдатель"}
    st.markdown(
        f"**{user.get('display_name') or user.get('username', '')}**  \n"
        f"роль: {role_labels.get(user.get('role', ''), user.get('role', '—'))}"
    )
    if st.button("Выйти", use_container_width=True):
        # Выход не должен падать из-за недоступной сети: токен забываемся локально в любом случае.
        with contextlib.suppress(Exception):
            client.logout()
        st.session_state.pop("auth_token", None)
        st.session_state.pop("auth_user", None)
        st.rerun()
    health = None
    try:
        health = client.health()
    except Exception as exc:  # noqa: BLE001 - панель обязана пережить недоступный backend
        st.error(f"Backend недоступен:\n{exc}")
    if health:
        provider = health.get("provider", {})
        st.success(f"Backend: {health.get('status')} · БД: {health.get('database')}")
        if provider.get("is_live"):
            st.warning(f"LLM: {provider.get('name')} / {provider.get('model')} (тратит деньги)")
        else:
            st.warning(f"LLM: {provider.get('name')} (офлайн, тестовый) — модель не вызывается")
            if provider.get("hint"):
                st.caption(provider["hint"])
        st.caption(f"Промпт: {provider.get('prompt_version')}")
    st.caption(
        "Реальные площадки и автоотправка откликов в MVP не подключены (ТЗ §22)."
    )

navigation.run()
