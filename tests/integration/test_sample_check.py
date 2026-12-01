"""Приёмка проверки на письмах заказчика (продажный контур).

Обещание в письме и на демонстрации звучит так: «пришлите 15–20 писем — покажем, как система
их разберёт». Тест доказывает, что обещание выполнимо и считается тем же путём, что боевой
контур:

* письма из папки `.eml` читаются как настоящие (тема, тело, отправитель);
* сумма берётся из текста, иначе любое письмо уходит человеку и проверка выглядит сломанной;
* решения те же, что в демо и на контуре: «принять» при сумме, «человеку» без суммы
  и при стоп-слове;
* отчёт называет причину у каждого письма — клиенту показывают не «ИИ поработал», а разбор.
"""

from __future__ import annotations

import asyncio
import json
from email.message import EmailMessage as PyEmail

import pytest

from app.config import Settings
from app.domain.pack import pack_by_id
from app.domain.rules_provider import RulesProvider
from app.domain.sample_check import (
    DECISION_LABELS,
    SampleCheckError,
    load_letters,
    render_check,
    run_check,
)
from app.domain.services.analysis_service import AnalysisService
from app.domain.services.audit_service import AuditService
from app.infrastructure.database.database import Database
from app.infrastructure.database.repositories import (
    AnalysisRepository,
    AuditRepository,
    OrderRepository,
    ProfileRepository,
    RunRepository,
    SettingsRepository,
)
from app.infrastructure.llm.mock_adapter import MockProvider


def _eml(path, subject, body, sender="client@example.com"):
    message = PyEmail()
    message["Message-ID"] = f"<{abs(hash(subject))}@example>"
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = "info@company.ru"
    message.set_content(body)
    path.write_bytes(message.as_bytes())
    return path


@pytest.fixture()
def letters_dir(tmp_path):
    folder = tmp_path / "letters"
    folder.mkdir()
    _eml(folder / "1.eml", "Счёт за март", "Прошу выставить счёт за март, сумма 48000 рублей.")
    _eml(folder / "2.eml", "Нужна консультация", "Подскажите, работаете ли вы с регионами?")
    _eml(folder / "3.eml", "Сделайте бесплатно", "Сделайте бесплатно, потом отблагодарим, сумма 20000.")
    return folder


@pytest.fixture()
def service(tmp_path):
    database = Database(f"sqlite:///{(tmp_path / 'check.db').as_posix()}")
    database.create_all()
    session = database.new_session()
    settings = Settings(_env_file=None, app_env="test", llm_provider="mock", min_description_chars=40)
    profiles = ProfileRepository(session)
    profile = profiles.ensure_default()
    profiles.update_profile(profile.id, {"preferences": {**(profile.preferences or {}), "pack_id": "incoming-requests"}})
    service = AnalysisService(
        order_repository=OrderRepository(session),
        profile_repository=profiles,
        analysis_repository=AnalysisRepository(session),
        audit_service=AuditService(AuditRepository(session)),
        llm_provider=MockProvider(),
        settings=settings,
        run_repository=RunRepository(session),
        rules=RulesProvider(
            repository=SettingsRepository(session),
            settings=settings,
            pack=pack_by_id("incoming-requests").defaults,
        ),
    )
    try:
        yield service, OrderRepository(session), session
    finally:
        database.dispose()


def test_letters_are_read_from_eml_folder(letters_dir):
    letters = load_letters(letters_dir)
    assert len(letters) == 3
    assert letters[0]["title"] == "Счёт за март"
    assert letters[0]["amount"] == 48000, "сумма обязана извлекаться из тела письма"
    assert letters[1]["amount"] is None
    assert letters[0]["client"] == "client@example.com"


def test_json_input_is_supported_too(tmp_path):
    file = tmp_path / "letters.json"
    file.write_text(
        json.dumps([{"title": "Акт", "body": "Нужен акт сверки, стоимость 12500 руб."}]),
        encoding="utf-8",
    )
    letters = load_letters(file)
    assert letters[0]["amount"] == 12500


def test_empty_input_is_named_error_not_silence(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(SampleCheckError) as exc:
        load_letters(empty)
    assert ".eml" in str(exc.value)

    broken = tmp_path / "broken.jsonl"
    broken.write_text("", encoding="utf-8")
    with pytest.raises(SampleCheckError):
        load_letters(broken)


def test_check_reproduces_live_decisions(letters_dir, service):
    analysis, orders, _session = service
    letters = load_letters(letters_dir)
    checked = asyncio.run(run_check(analysis, orders, letters))

    assert len(checked) == 3
    by_title = {item.title: item for item in checked}
    assert by_title["Счёт за март"].decision == "apply"
    assert by_title["Нужна консультация"].decision == "review"
    assert by_title["Нужна консультация"].reason, "у отказа решать должна быть причина"
    assert by_title["Сделайте бесплатно"].decision == "review"
    assert "бесплатно" in by_title["Сделайте бесплатно"].reason.lower()


def test_report_is_readable_by_the_client(letters_dir, service):
    analysis, orders, _session = service
    checked = asyncio.run(run_check(analysis, orders, load_letters(letters_dir)))
    report = render_check(checked)

    assert "Проверка на письмах заказчика" in report
    assert "Писем: 3" in report
    assert "48 000 ₽" in report, "сумма должна быть видна в отчёте"
    assert "не указана" in report
    assert "принять в работу" in report and "отдать человеку" in report
    assert all(label in report for label in ("принять в работу", "отдать человеку"))
    # Строки отчёта — таблица, а не абзац: клиент читает по одной заявке.
    table_rows = [
        line
        for line in report.splitlines()
        if line.count("|") == 3 and not line.startswith("---") and not line.startswith("Письмо |")
    ]
    assert len(table_rows) == 3


def test_report_does_not_use_freelance_words(letters_dir, service):
    analysis, orders, _session = service
    checked = asyncio.run(run_check(analysis, orders, load_letters(letters_dir)))
    report = render_check(checked).lower()
    for word in pack_by_id("incoming-requests").forbidden_words():
        assert word.lower() not in report, f"в отчёте для заказчика встретилось «{word}»"


def test_decision_labels_cover_both_packs():
    # Пакеты называют решения по-разному; отчёт обязан понимать оба словаря.
    assert DECISION_LABELS["apply"] == "принять в работу"
    assert DECISION_LABELS["accept"] == "принять в работу"
    assert DECISION_LABELS["escalate"] == "отдать человеку"
