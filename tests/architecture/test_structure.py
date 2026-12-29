"""The layout rules, read from the source with ast: file size, import direction, one egress
module and the shape of every route package.

Each check takes a tree root, so it runs on the repository and on small trees that break it.
"""

# Standard library
import ast
from collections.abc import Iterator
from pathlib import Path

# Third party
import pytest

ROOT = Path(__file__).resolve().parents[2]
MAX_LINES = 1000
SIZE_ROOTS = ("app", "tests", "migrations", "scripts")
EGRESS = "app/services/nhentai/client.py"
EGRESS_ROOTS = ("app", "migrations", "scripts")
ROUTES = "app/api/routes"
HTTP = ("fastapi", "starlette")
LOGGING = "app/core/logging"
# Building these anywhere else would write lines past the one formatter that redacts them.
LOG_BUILDERS = ("Formatter", "Handler", "FileHandler", "StreamHandler", "RotatingFileHandler")
# What each layer must never import: api -> services -> db, core under all of them.
LAYER_BANS = {
    "app/api": ("app.db", "app.cli", "app.main"),
    "app/services": ("app.api", "app.cli", "app.main", *HTTP),
    "app/core": ("app.api", "app.services", "app.db", "app.cli", "app.main", *HTTP),
    "app/db": ("app.api", "app.services", "app.cli", "app.main", *HTTP),
}


def python_files(root: Path, folders: tuple[str, ...]) -> Iterator[Path]:
    for folder in folders:
        if (root / folder).is_dir():
            yield from sorted((root / folder).rglob("*.py"))


def imported_names(path: Path, root: Path) -> set[str]:
    """Every module path imports anywhere in it, `from a import b` counted as a and a.b."""
    names: set[str] = set()
    package = list(path.relative_to(root).with_suffix("").parts[:-1])
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def is_under(name: str, banned: str) -> bool:
    return name == banned or name.startswith(banned + ".")


def too_long(root: Path) -> list[str]:
    found = []
    for path in python_files(root, SIZE_ROOTS):
        count = len(path.read_bytes().splitlines())
        if count > MAX_LINES:
            found.append(f"{path.relative_to(root).as_posix()}: {count} lines")
    return found


def crossings(root: Path) -> list[str]:
    found = []
    for layer, bans in LAYER_BANS.items():
        for path in python_files(root, (layer,)):
            names = imported_names(path, root)
            for banned in bans:
                if any(is_under(name, banned) for name in names):
                    found.append(f"{path.relative_to(root).as_posix()} imports {banned}")
    return found


def egress_leaks(root: Path) -> list[str]:
    found = []
    for path in python_files(root, EGRESS_ROOTS):
        relative = path.relative_to(root).as_posix()
        if relative != EGRESS and any(is_under(n, "httpx") for n in imported_names(path, root)):
            found.append(relative)
    return found


def route_gaps(root: Path) -> list[str]:
    found = []
    for package in sorted(p for p in (root / ROUTES).iterdir() if p.is_dir()):
        if package.name == "__pycache__":
            continue
        name = package.relative_to(root).as_posix()
        found += [
            f"{name}: no {f}" for f in ("router.py", "schemas.py") if not (package / f).is_file()
        ]
        router = package / "router.py"
        if not router.is_file():
            continue
        tree = ast.parse(router.read_bytes())
        if any(isinstance(node, ast.ClassDef) for node in ast.walk(tree)):
            found.append(f"{name}/router.py defines a class")
        if any(is_under(n, "pydantic") for n in imported_names(router, root)):
            found.append(f"{name}/router.py imports pydantic")
    return found


def called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def log_builders(root: Path) -> list[str]:
    """Formatters and handlers built outside the logging package."""
    found = []
    for path in python_files(root, ("app",)):
        relative = path.relative_to(root).as_posix()
        if relative.startswith(LOGGING + "/"):
            continue
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Call) and called_name(node) in LOG_BUILDERS:
                found.append(f"{relative}:{node.lineno} builds {called_name(node)}")
    return found


def context_drops(root: Path) -> list[str]:
    """A .submit( whose first argument is not a copied context's run, so the thread's lines
    would lose their req, op and actor."""
    found = []
    for path in python_files(root, ("app",)):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if not (isinstance(node, ast.Call) and called_name(node) == "submit"):
                continue
            target = node.args[0] if node.args else None
            carried = (
                isinstance(target, ast.Attribute)
                and target.attr == "run"
                and isinstance(target.value, ast.Call)
                and called_name(target.value) == "copy_context"
            )
            if not carried:
                found.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    return found


def test_the_repository_keeps_every_rule() -> None:
    assert too_long(ROOT) == []
    assert crossings(ROOT) == []
    assert egress_leaks(ROOT) == []
    assert route_gaps(ROOT) == []
    assert log_builders(ROOT) == []
    assert context_drops(ROOT) == []


def test_the_checks_see_the_repository() -> None:
    assert ROOT / EGRESS in set(python_files(ROOT, EGRESS_ROOTS))
    assert "httpx" in imported_names(ROOT / EGRESS, ROOT)
    assert (ROOT / ROUTES / "runs" / "router.py").is_file()


def write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("folder", SIZE_ROOTS)
def test_a_file_of_1000_lines_passes_and_one_more_line_fails(tmp_path: Path, folder: str) -> None:
    write(tmp_path, f"{folder}/deep/module.py", "x = 1\n" * MAX_LINES)
    assert too_long(tmp_path) == []
    write(tmp_path, f"{folder}/deep/module.py", "x = 1\n" * (MAX_LINES + 1))
    assert too_long(tmp_path) == [f"{folder}/deep/module.py: 1001 lines"]


def test_a_long_file_outside_the_checked_folders_is_not_counted(tmp_path: Path) -> None:
    write(tmp_path, "frontend/module.py", "x = 1\n" * (MAX_LINES + 1))
    assert too_long(tmp_path) == []


@pytest.mark.parametrize(
    ("relative", "source"),
    [
        ("app/api/routes/x/router.py", "from app.db.models import Hentai\n"),
        ("app/api/deps.py", "import app.db.session\n"),
        ("app/api/deps.py", "from app import db\n"),
        ("app/api/deps.py", "from app import main\n"),
        ("app/api/deps.py", "def f():\n    from app.db import session\n"),
        ("app/services/runtime.py", "from app.api.deps import RuntimeDep\n"),
        ("app/services/runtime.py", "from app.cli import main\n"),
        ("app/services/auth/x.py", "from fastapi import HTTPException\n"),
        ("app/services/auth/x.py", "import starlette.exceptions\n"),
        ("app/core/x.py", "from app.services import settings\n"),
        ("app/core/x.py", "from app.db.session import write\n"),
        ("app/core/x.py", "from app.api import errors\n"),
        ("app/db/x.py", "from app.services.runtime import Runtime\n"),
        ("app/db/x.py", "from app.api.schemas import RowId\n"),
        ("app/db/x.py", "from .. import main\n"),
    ],
)
def test_an_import_against_the_direction_is_found(
    tmp_path: Path, relative: str, source: str
) -> None:
    write(tmp_path, relative, source)
    assert len(crossings(tmp_path)) == 1


@pytest.mark.parametrize(
    ("relative", "source"),
    [
        ("app/api/deps.py", "from app.services.runtime import Runtime\n"),
        ("app/api/deps.py", "from app.core.validation import MAX_SQLITE_INTEGER\n"),
        ("app/api/deps.py", "from fastapi import HTTPException\n"),
        ("app/api/deps.py", "from app.dbx import thing\n"),
        ("app/services/x.py", "from app.db.session import write\n"),
        ("app/services/x.py", "from app.core.logging import log_failure\n"),
        ("app/services/x.py", "import fastapix\n"),
        ("app/db/x.py", "from app.core.validation import is_int_in\n"),
        ("app/db/x.py", "from . import models\n"),
        ("app/core/x.py", "from app.core import files\n"),
        ("app/cli/main.py", "from app.db.adopt import prepare_database\n"),
        ("app/main.py", "from app.api import errors\n"),
    ],
)
def test_an_import_along_the_direction_is_allowed(
    tmp_path: Path, relative: str, source: str
) -> None:
    write(tmp_path, relative, source)
    assert crossings(tmp_path) == []


@pytest.mark.parametrize(
    ("relative", "source"),
    [
        ("app/services/nhentai/gallery.py", "import httpx\n"),
        ("app/services/x.py", "from httpx import Client\n"),
        ("app/api/x.py", "def f():\n    import httpx._client\n"),
        ("scripts/x.py", "import httpx\n"),
        ("migrations/env.py", "from httpx import get\n"),
    ],
)
def test_httpx_outside_the_egress_client_is_found(
    tmp_path: Path, relative: str, source: str
) -> None:
    write(tmp_path, relative, source)
    assert egress_leaks(tmp_path) == [relative]


def test_httpx_in_the_egress_client_or_the_tests_is_allowed(tmp_path: Path) -> None:
    write(tmp_path, EGRESS, "import httpx\n")
    write(tmp_path, "tests/services/test_x.py", "import httpx\n")
    write(tmp_path, "app/services/x.py", "import httpxx\n")
    assert egress_leaks(tmp_path) == []


ROUTER = "from fastapi import APIRouter\n\nrouter = APIRouter()\n"
SCHEMAS = "from pydantic import BaseModel\n\n\nclass Body(BaseModel):\n    key: str\n"


def test_a_route_package_with_a_router_and_schemas_passes(tmp_path: Path) -> None:
    write(tmp_path, f"{ROUTES}/things/router.py", ROUTER)
    write(tmp_path, f"{ROUTES}/things/schemas.py", SCHEMAS)
    write(tmp_path, f"{ROUTES}/__init__.py", "")
    assert route_gaps(tmp_path) == []


@pytest.mark.parametrize(
    ("files", "gap"),
    [
        ({"router.py": ROUTER}, "no schemas.py"),
        ({"schemas.py": SCHEMAS}, "no router.py"),
        (
            {"router.py": ROUTER + "\n\nclass Body:\n    key: str\n", "schemas.py": ""},
            "router.py defines a class",
        ),
        (
            {"router.py": "from pydantic import Field\n" + ROUTER, "schemas.py": ""},
            "router.py imports pydantic",
        ),
    ],
)
def test_a_route_package_missing_a_part_or_holding_models_is_found(
    tmp_path: Path, files: dict[str, str], gap: str
) -> None:
    for name, text in files.items():
        write(tmp_path, f"{ROUTES}/things/{name}", text)
    found = route_gaps(tmp_path)
    assert len(found) == 1 and found[0].endswith(gap)


@pytest.mark.parametrize(
    ("source", "built"),
    [
        ("import logging\nf = logging.Formatter('%(message)s')\n", "Formatter"),
        ("from logging import FileHandler\nh = FileHandler('x.log')\n", "FileHandler"),
        ("import logging\nh = logging.StreamHandler()\n", "StreamHandler"),
        ("import logging.handlers as h\nx = h.RotatingFileHandler('x')\n", "RotatingFileHandler"),
    ],
)
def test_a_formatter_or_handler_built_outside_the_logging_package_is_found(
    tmp_path: Path, source: str, built: str
) -> None:
    write(tmp_path, "app/services/x.py", source)
    write(tmp_path, f"{LOGGING}/handlers.py", source)
    assert log_builders(tmp_path) == [f"app/services/x.py:2 builds {built}"]


def test_using_the_logging_package_or_getlogger_is_allowed(tmp_path: Path) -> None:
    write(
        tmp_path,
        "app/services/x.py",
        "import logging\nfrom app.core.logging import prepared\nlog = logging.getLogger(__name__)\n",
    )
    assert log_builders(tmp_path) == []


@pytest.mark.parametrize(
    "call",
    [
        "pool.submit(work, 1)",
        "pool.submit(context.run, work)",
        "pool.submit(copy_context, work)",
        "pool.submit()",
    ],
)
def test_a_submit_that_drops_the_context_is_found(tmp_path: Path, call: str) -> None:
    write(tmp_path, "app/services/x.py", f"x = 1\n{call}\n")
    assert context_drops(tmp_path) == ["app/services/x.py:2"]


@pytest.mark.parametrize(
    "call",
    ["pool.submit(contextvars.copy_context().run, work, 1)", "pool.submit(copy_context().run, f)"],
)
def test_a_submit_that_carries_a_copied_context_is_allowed(tmp_path: Path, call: str) -> None:
    write(tmp_path, "app/services/x.py", f"{call}\n")
    assert context_drops(tmp_path) == []
