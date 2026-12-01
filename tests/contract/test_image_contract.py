"""Контракт образа: Dockerfile копирует всё, что код читает во время работы.

Почему это тест, а не «посмотрел глазами»: контейнер собирается успешно и падает на старте,
если в образ не попал каталог с миграциями или пакетами правил. Это ошибка, которую нельзя
увидеть на своей машине — там эти каталоги просто лежат рядом.

Правило: каталог, путь к которому зашит в код, обязан быть в `COPY` бэкенд-образа.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent

# Каталоги, которые читаются в рантайме (не только в тестах).
RUNTIME_DIRS = ("migrations", "packs", "prompts")

# Настройки, без которых каналы и отчёты молча выключаются внутри контейнера.
COMPOSE_SETTINGS = (
    "FORM_SECRET",
    "EMAIL_HOST",
    "EMAIL_USER",
    "EMAIL_PASSWORD",
    "SMTP_HOST",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "REPORT_TO",
)


def _copy_sources(dockerfile: Path) -> set[str]:
    sources: set[str] = set()
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\s*COPY\s+(.+?)\s+\S+\s*$", line)
        if not match:
            continue
        for part in match.group(1).split():
            if part.startswith("--"):
                continue
            sources.add(part.strip("./"))
    return sources


@pytest.mark.parametrize("directory", RUNTIME_DIRS)
def test_backend_image_copies_runtime_directory(directory):
    assert (ROOT / directory).is_dir(), f"нет каталога {directory} в репозитории"
    sources = _copy_sources(ROOT / "Dockerfile.backend")
    assert directory in sources, (
        f"Dockerfile.backend не копирует {directory}/ — контейнер упадёт на старте, "
        f"хотя сборка пройдёт. Скопировано: {sorted(sources)}"
    )


def test_compose_passes_channel_and_report_settings():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    missing = [name for name in COMPOSE_SETTINGS if name not in compose]
    assert not missing, (
        "docker-compose.yml не передаёт настройки каналов/отчётов: "
        + ", ".join(missing)
        + ". В контейнере они останутся пустыми, и приём заявок будет выключен."
    )


def test_code_reads_only_directories_that_are_copied():
    """Обратная проверка: пути, зашитые в код, не выходят за пределы скопированного."""
    patterns = {
        "packs": re.compile(r"PACKS_DIR\s*=\s*Path\([^)]*\"packs\"\)"),
        "migrations": re.compile(r"\"migrations\""),
    }
    sources = _copy_sources(ROOT / "Dockerfile.backend")
    for directory, pattern in patterns.items():
        hits = [
            path
            for path in (ROOT / "app").rglob("*.py")
            if pattern.search(path.read_text(encoding="utf-8", errors="ignore"))
        ]
        if hits:
            assert directory in sources, f"{directory}/ читается кодом ({hits[0].name}), но не в образе"
