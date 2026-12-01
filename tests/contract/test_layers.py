"""Гейты слоёв (этап 3, пункт 4): домен не знает о базе, API не знает об ORM.

Зачем свой сканер, а не `import-linter`: правило нужно одно и проверяемое, а лишняя
зависимость в продукте — лишняя установка у заказчика. Сканер читает импорты через `ast`,
поэтому не спотыкается о строки и комментарии.

Гейт с известными нарушениями — не «зелёный свет», а список долгов. Поэтому:
  * `KNOWN_*` — точный перечень текущих нарушений; добавление нового падает;
  * счётчик (`test_debt_count_is_known`) заставляет обновлять список, когда долг уменьшают,
    и не даёт «незаметно» нарастить его;
  * гейт проверен мутацией: подложенный импорт он обязан поймать.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

# Домен — ядро: он не имеет права знать ни о веб-слое, ни о базе, ни о конфиге установки.
DOMAIN_FORBIDDEN = ("app.api", "app.infrastructure", "app.config")
# API говорит с доменом и с репозиториями, но не с ORM-моделями напрямую: иначе любая
# миграция начинает требовать правки роутера.
API_FORBIDDEN = ("app.infrastructure.database.models",)

# Долг домена закрыт 01.12.2026: сервисы берут настройки через протокол, ошибки и стоимость
# модели — из `app.domain.llm_contract`, пароли и токены — из `app.domain.security`,
# нормализацию заказов — из `app.domain.sources`. Список пуст намеренно: любое новое
# нарушение — красный тест, а не «ещё один пункт долга».
KNOWN_DOMAIN_VIOLATIONS: set[tuple[str, str]] = set()

# Долг API закрыт 01.12.2026: журнал откликов и загрузка недели ходят через репозитории
# (`ResponseRepository`, `OrderRepository.approved`), а не через ORM-модели.
KNOWN_API_VIOLATIONS: set[tuple[str, str]] = set()


def _imports_of(path: Path) -> list[str]:
    """Все импортированные модули файла: и `import x`, и `from x import y`."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
    return modules


def violations(root: Path, forbidden: tuple[str, ...], *, relative_to: Path | None = None) -> set:
    """Нарушения вида (путь_файла, импортированный_модуль)."""
    base = relative_to or root
    found: set[tuple[str, str]] = set()
    for path in sorted(root.rglob("*.py")):
        for module in _imports_of(path):
            if any(module == bad or module.startswith(bad + ".") for bad in forbidden):
                found.add((path.relative_to(base).as_posix(), module))
    return found


def test_domain_has_no_new_violations():
    found = violations(ROOT / "app" / "domain", DOMAIN_FORBIDDEN, relative_to=ROOT)
    new = found - KNOWN_DOMAIN_VIOLATIONS
    assert not new, (
        "домен импортирует то, чего не должен: "
        + ", ".join(f"{path} -> {module}" for path, module in sorted(new))
    )


def test_api_has_no_new_violations():
    found = violations(ROOT / "app" / "api", API_FORBIDDEN, relative_to=ROOT)
    new = found - KNOWN_API_VIOLATIONS
    assert not new, (
        "API трогает ORM-модели напрямую: "
        + ", ".join(f"{path} -> {module}" for path, module in sorted(new))
    )


def test_api_is_actually_clean():
    found = violations(ROOT / "app" / "api", API_FORBIDDEN, relative_to=ROOT)
    assert not found, "API трогает ORM-модели: " + ", ".join(
        f"{path} -> {module}" for path, module in sorted(found)
    )


def test_domain_is_actually_clean():
    """Домен без долга: если список снова заполнится, этот тест объяснит, что произошло."""
    found = violations(ROOT / "app" / "domain", DOMAIN_FORBIDDEN, relative_to=ROOT)
    assert not found, (
        "домен обязан быть чистым; ввозврат долга — осознанное решение, а не случайность: "
        + ", ".join(f"{path} -> {module}" for path, module in sorted(found))
    )


def test_debt_count_is_known():
    """Долг должен уменьшаться осознанно: закрыл нарушение — убери строку из списка."""
    domain = violations(ROOT / "app" / "domain", DOMAIN_FORBIDDEN, relative_to=ROOT)
    api = violations(ROOT / "app" / "api", API_FORBIDDEN, relative_to=ROOT)
    assert len(domain) == len(KNOWN_DOMAIN_VIOLATIONS), (
        f"нарушений домена {len(domain)}, в списке {len(KNOWN_DOMAIN_VIOLATIONS)}: обнови список"
    )
    assert len(api) == len(KNOWN_API_VIOLATIONS), (
        f"нарушений API {len(api)}, в списке {len(KNOWN_API_VIOLATIONS)}: обнови список"
    )


def test_gate_catches_a_planted_violation(tmp_path):
    """Мутация: гейт обязан покраснеть на подложенном импорте, иначе он декорация."""
    package = tmp_path / "app" / "domain"
    package.mkdir(parents=True)
    (package / "clean.py").write_text("from dataclasses import dataclass\n", encoding="utf-8")
    assert violations(package, DOMAIN_FORBIDDEN) == set()

    (package / "dirty.py").write_text(
        "from app.infrastructure.database.models import OrderModel\n", encoding="utf-8"
    )
    found = violations(package, DOMAIN_FORBIDDEN)
    assert found == {("dirty.py", "app.infrastructure.database.models")}


def test_gate_ignores_mentions_in_strings_and_comments(tmp_path):
    """Строка с именем модуля — не импорт: гейт не должен ругаться на документацию."""
    package = tmp_path / "app" / "domain"
    package.mkdir(parents=True)
    (package / "note.py").write_text(
        '"""Домен не импортирует app.infrastructure — это правило."""\n'
        "# см. app.config, но не импортируем\n"
        'TEXT = "from app.infrastructure import x"\n',
        encoding="utf-8",
    )
    assert violations(package, DOMAIN_FORBIDDEN) == set()


def test_domain_imports_without_sqlalchemy_or_config(tmp_path):
    """Приёмка портов: ядро грузится там, где нет ни базы, ни установки.

    Проверка на уровне процесса: блокируем импорты `sqlalchemy`, `app.config`,
    `app.infrastructure`, `fastapi` и загружаем сервисы. Если домен снова потянет
    инфраструктуру, тест покраснеет с именем запрещённого модуля.
    """
    import subprocess
    import sys

    script = """
import sys
from importlib.abc import MetaPathFinder

BLOCKED = {"sqlalchemy", "app.config", "app.infrastructure", "app.api", "fastapi", "starlette"}

class Block(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        root = fullname.split(".")[0]
        if root in BLOCKED or fullname in BLOCKED:
            raise ImportError(f"заблокирован импорт: {fullname}")
        return None

sys.meta_path.insert(0, Block())

import app.domain.services.analysis_service as analysis
import app.domain.services.order_service as orders
import app.domain.services.auth_service as auth
import app.domain.field_registry as registry
import app.domain.pack as pack
import app.domain.llm_contract as contract

print("ok")
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr.strip()[-2000:]
    assert "ok" in result.stdout
