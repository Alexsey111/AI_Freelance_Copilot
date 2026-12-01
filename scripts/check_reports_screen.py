"""Проверка экрана «Отчёты» без браузера: Streamlit AppTest против живого backend.

Почему так, а не «открыть в браузере руками»: экран, который «вроде работает», ломается на
пустых данных, на отсутствующем SMTP и на длинном периоде. AppTest прогоняет скрипт страницы
по-настоящему — с настоящими HTTP-запросами к поднятому uvicorn, — и падает, если виджет
не построился.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import requests
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parent.parent
PORT = 8123
PASSWORD = "ui-test-password-123"


def wait_backend(url: str, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(f"{url}/api/v1/health", timeout=2).status_code < 500:
                return
        except requests.RequestException:
            time.sleep(0.5)
    raise SystemExit("backend не поднялся")


def main() -> int:
    db = ROOT / "data" / "ui-reports-check.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    env = {
        **os.environ,
        "APP_ENV": "test",
        "DATABASE_URL": f"sqlite:///{db.as_posix()}",
        "LLM_PROVIDER": "mock",
        "AUTH_BOOTSTRAP_PASSWORD": PASSWORD,
        "MIN_DESCRIPTION_CHARS": "40",
    }
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT), "--log-level", "warning"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_backend(f"http://127.0.0.1:{PORT}")
        login = requests.post(
            f"http://127.0.0.1:{PORT}/api/v1/auth/login",
            json={"username": "admin", "password": PASSWORD},
            timeout=10,
        )
        login.raise_for_status()
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # Данные: одна заявка, один разбор — чтобы экран показывал числа, а не нули.
        order = requests.post(
            f"http://127.0.0.1:{PORT}/api/v1/orders",
            headers=headers,
            json={
                "title": "Счёт за март",
                "description": "Прошу выставить счёт за март, сумма 48000 рублей, реквизиты прежние.",
                "budget_min": 48000,
                "source": "manual",
            },
            timeout=10,
        )
        order.raise_for_status()
        order_id = order.json()["id"]
        requests.post(
            f"http://127.0.0.1:{PORT}/api/v1/orders/{order_id}/analyze", headers=headers, json={}, timeout=60
        ).raise_for_status()

        os.environ["BACKEND_URL"] = f"http://127.0.0.1:{PORT}"
        at = AppTest.from_file(str(ROOT / "frontend" / "streamlit" / "pages" / "reports.py"), default_timeout=90)
        at.session_state["auth_token"] = token
        at.session_state["auth_user"] = {"username": "admin", "role": "admin"}
        at.run()

        assert not at.exception, at.exception
        labels = [metric.label for metric in at.metric]
        values = {metric.label: metric.value for metric in at.metric}
        print("метрики:", values)
        assert "Пришло" in labels and "Потеряно (нет разбора)" in labels
        assert values.get("Пришло") in ("1", 1), values
        assert len(at.dataframe) == 1, "таблица журнала не построилась"
        assert len(at.download_button) == 2, "нет кнопок выгрузки CSV и Excel"
        print("экран «Отчёты» построен, строк в журнале: 1")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
