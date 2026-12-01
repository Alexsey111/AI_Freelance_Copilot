"""Экран «Отчёты»: числа за период, журнал, выгрузка в Excel, письмо руководителю.

Почему отдельный экран, а не ещё один блок на «Обзоре»: «Обзор» — про сегодняшнее состояние,
а отчёт — про период и про то, что уйдёт руководителю письмом. Смешивать их значит получить
экран, на котором непонятно, какие числа за какой срок.

Что важно в реализации:
* числа берутся из `/reports/summary` — того же источника, что и письмо: расхождение между
  экраном и письмом убивает доверие к обоим;
* выгрузка — отдельные кнопки: файл отдаёт backend, панель не собирает CSV сама (иначе правила
  разделителя и BOM разъедутся с тем, что уходит из API);
* отправка письма — только по явному адресу и с подтверждением результата: «нажал — тишина»
  не годится, руководитель должен знать, ушло или нет.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ui import ORDER_STATUS_LABELS, api_guard, get_client, pack_decision_words  # noqa: E402

client = get_client()

st.title("Отчёты")
st.caption("Числа за период, журнал заявок и письмо руководителю.")

top = st.columns([1, 1, 2])
days = top[0].selectbox("Период", [1, 7, 30, 90, 365], index=1, format_func=lambda value: f"{value} дн.")
sla_hours = top[1].number_input("SLA, ч", min_value=1, max_value=168, value=4, step=1)

summary = api_guard(client.report_summary, days=days, sla_hours=sla_hours)
if summary is None:
    st.stop()

data = summary["data"]
st.caption(f"Период: {data['period_from'][:16].replace('T', ' ')} — {data['period_to'][:16].replace('T', ' ')}")

row1 = st.columns(4)
row1[0].metric("Пришло", data["received"])
row1[1].metric("Обработано", data["processed"])
row1[2].metric("Ждёт человека", data["awaiting_human"])
row1[3].metric("Потеряно (нет разбора)", data["lost"])

row2 = st.columns(4)
row2[0].metric("Ошибок разбора", data["failed"])
row2[1].metric(
    "Средний ответ",
    "нет данных" if data["avg_response_hours"] is None else f"{data['avg_response_hours']:.1f} ч",
)
row2[2].metric(
    "Расход",
    # Длинная фраза обрезается в плитке («нет данны…»): прочерк и пояснение ниже
    # честнее и не ломает вёрстку.
    "—" if data["cost_rub"] is None else f"{data['cost_rub']:,.2f} ₽",
    help="у разборов нет цены модели: задайте цену за миллион токенов в настройках",
)
channels = data.get("by_channel") or {}
row2[3].metric("Каналов", len(channels))

if channels:
    st.caption("По каналам: " + ", ".join(f"{name} — {count}" for name, count in sorted(channels.items())))

if data["lost"]:
    st.warning(
        f"{data['lost']} заявок ждут разбора дольше {sla_hours} ч. Это те, о которых клиент "
        "уже написал повторно."
    )
if data["failed"]:
    st.error(f"{data['failed']} разборов упали с ошибкой за период — проверьте провайдера модели.")

st.divider()

st.subheader("Журнал заявок")
journal = api_guard(client.report_journal, days=days)
if journal:
    frame = pd.DataFrame(journal["data"])
    labels = {
        "id": "№",
        "created_at": "Создана",
        "source": "Канал",
        "title": "Тема",
        "client": "Клиент",
        "status": "Статус",
        "budget_min": "Сумма",
        "recommendation": "Решение",
        "needs_review": "На проверке",
        "match_score": "Совпадение",
        "error": "Ошибка",
        "cost_rub": "Расход",
    }
    # Сырые значения перечислений в таблицу не отдаём: «apply» и «analyzed» —
    # это внутренние ключи, руководитель должен читать «принять» и «разобран».
    words = pack_decision_words(client)
    if "recommendation" in frame.columns:
        frame["recommendation"] = frame["recommendation"].map(
            lambda value: words.get(value, value) if isinstance(value, str) else value
        )
    if "status" in frame.columns:
        frame["status"] = frame["status"].map(
            lambda value: ORDER_STATUS_LABELS.get(value, value) if isinstance(value, str) else value
        )
    st.dataframe(
        frame.rename(columns=labels),
        width="stretch",
        hide_index=True,
        column_config={
            "Создана": st.column_config.DatetimeColumn(format="DD.MM.YYYY HH:mm"),
            "Сумма": st.column_config.NumberColumn(format="%d ₽"),
            "Расход": st.column_config.NumberColumn(format="%.2f ₽"),
        },
    )
    st.caption(f"Строк: {journal['count']}")
else:
    st.info("За период заявок нет.")

down = st.columns(2)
csv_bytes = api_guard(client.report_file, "csv", days=days)
if csv_bytes:
    down[0].download_button(
        "Скачать CSV (Excel)",
        data=csv_bytes,
        file_name=f"journal-{days}d.csv",
        mime="text/csv",
        width="stretch",
    )
xlsx_bytes = api_guard(client.report_file, "xlsx", days=days)
if xlsx_bytes:
    down[1].download_button(
        "Скачать Excel",
        data=xlsx_bytes,
        file_name=f"journal-{days}d.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        width="stretch",
    )

st.divider()

st.subheader("Письмо руководителю")
st.caption("Уходит тот же отчёт, что на экране. Отправка требует настроенного SMTP на сервере.")
with st.form("send_report"):
    to = st.text_input("Адрес получателя", placeholder="boss@company.ru")
    submitted = st.form_submit_button("Отправить отчёт", type="primary")
if submitted:
    if "@" not in to or len(to) < 5:
        st.error("Укажите адрес вида boss@company.ru")
    else:
        try:
            result = client.send_report(to.strip(), days=days, sla_hours=sla_hours)
        except Exception as exc:  # noqa: BLE001 - текст сервера понятнее трейсбека
            st.error(f"Письмо не отправлено: {exc}")
        else:
            st.success(
                f"Отчёт отправлен на {result['to']}: пришло {result['data']['received']}, "
                f"ждёт человека {result['data']['awaiting_human']}."
            )

st.divider()
with st.expander("Текст отчёта (как в письме)"):
    st.code(summary["text"], language="text")
