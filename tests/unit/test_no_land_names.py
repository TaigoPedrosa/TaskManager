"""No surface tm exposes names anything with the stem `land`: the CLI's commands and options, the
config's keys, the status and event enums, the keys of `tm task get --json`, `tm decision get
--json` and the web body, the live ops, the frontmatter keys tm reads, and the text of every
guide, skill and command.

The only names kept are the old wording the migration steps and the history readers match, each
listed below by where it lives, and each must still exist there."""

import ast
import enum
import importlib
import inspect
import json
import re
import types
import typing
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from import_seed import seed_import
from pydantic import BaseModel
from support.closing import closed_with_test
from typer.main import get_command
from typer.testing import CliRunner

import taskmanager
from taskmanager.cli.main import app
from taskmanager.core import status as status_module
from taskmanager.core.models import Job
from taskmanager.core.models.runtime import JobPhase, PhasePart
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.engine.config import ProjectConfig
from taskmanager.renderers.importers import BulkImporter
from taskmanager.web import events as events_module
from taskmanager.web import live
from taskmanager.web.app import create_app

ROOT = Path(__file__).resolve().parents[2]
SRC = Path(taskmanager.__file__).resolve().parent

_LAND = re.compile(r"land(?:s|ed|ing|ings)?", re.IGNORECASE)

# Restore's upgrade reads the frontmatter key an older export stored.
EXEMPT_SYMBOLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("taskmanager.cli.commands.restore", "_keys_in_merge_words"),
    }
)
# The reviewer's grep matches the merge subjects git holds from before the rename.
EXEMPT_TEXT: frozenset[tuple[str, str]] = frozenset(
    {("src/taskmanager/guides/review.md", "(land [^ ]+ on|")}
)

TEXTS = (
    *sorted((SRC / "guides").glob("*.md")),
    *sorted((ROOT / "plugin" / "skills").rglob("*.md")),
    *sorted((ROOT / "plugin" / "commands").glob("*.md")),
    *sorted((ROOT / "plugin" / "agents").glob("*.md")),
)


def land_words(name: str) -> list[str]:
    """The words of `name` with the stem `land`, splitting snake, kebab and camel case."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return [w for w in re.findall(r"[A-Za-z]+", spaced) if _LAND.fullmatch(w)]


def landed(names: list[str]) -> list[str]:
    return sorted({n for n in names if land_words(n)})


def test_a_name_holding_the_stem_land_in_any_case_is_found() -> None:
    hits = ["blocks-landing", "land_order", "LANDED", "mdlLandings", "after_land", "lands"]
    misses = ["island", "merge_on", "blocks-merge", "Plane", "slander", "highlands"]
    assert landed(hits + misses) == sorted(hits)


def _cli(command: Any, path: str) -> Iterator[str]:
    yield path
    for param in command.params:
        yield f"{path} {param.name}"
        yield from (f"{path} {opt}" for opt in (*param.opts, *param.secondary_opts))
        yield from (f"{path} {param.name}={c}" for c in getattr(param.type, "choices", ()))
    for name, sub in (getattr(command, "commands", None) or {}).items():
        yield from _cli(sub, f"{path} {name}")


def test_no_command_path_option_or_choice_says_land() -> None:
    names = list(_cli(get_command(app), "tm"))

    assert landed(names) == []
    assert {"tm decision add --blocks-merge", "tm task condition add stage=merge"} <= set(names)


def _models(model: type[BaseModel], seen: set[type[BaseModel]]) -> Iterator[type[BaseModel]]:
    if model in seen:
        return
    seen.add(model)
    yield model
    for field in model.model_fields.values():
        for arg in _flat(field.annotation):
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                yield from _models(arg, seen)


def _flat(annotation: Any) -> Iterator[Any]:
    yield annotation
    for arg in typing.get_args(annotation):
        yield from _flat(arg)


def _config_names() -> Iterator[str]:
    for model in _models(ProjectConfig, set()):
        for name, field in model.model_fields.items():
            yield f"{model.__name__}.{name}"
            if field.alias:
                yield f"{model.__name__}.{field.alias}"
            for arg in _flat(field.annotation):
                if typing.get_origin(arg) is typing.Literal:
                    yield from (f"{model.__name__}.{name}={v}" for v in typing.get_args(arg))


def test_no_config_key_says_land() -> None:
    names = list(_config_names())

    assert landed(names) == []
    assert "RepoConfig.after_merge" in names


def _enum_names(module: types.ModuleType) -> Iterator[str]:
    for _, cls in inspect.getmembers(module, inspect.isclass):
        if issubclass(cls, enum.Enum) and cls.__module__ == module.__name__:
            yield cls.__name__
            for member in cls:
                yield f"{cls.__name__}.{member.name}={member.value}"


def test_no_status_or_event_enum_says_land() -> None:
    names = [n for m in (status_module, events_module) for n in _enum_names(m)]

    assert landed(names) == []
    assert "FindingSource.MERGE=merge" in names
    assert "EventType.MERGES=merges" in names


def _keys(value: Any, where: str = "") -> Iterator[str]:
    if isinstance(value, dict):
        for key, inner in value.items():
            yield f"{where}.{key}"
            yield from _keys(inner, f"{where}.{key}")
    elif isinstance(value, list):
        for inner in value:
            yield from _keys(inner, f"{where}[]")


def _estate(root: Path) -> dict[str, str]:
    """A spec, plan and task with a merge condition, a merge finding, a decision holding the
    task's merge and a merge job with a phase: what each JSON reader has a key for."""
    runner = CliRunner()

    def tm(*args: str) -> str:
        done = runner.invoke(app, [*args, "-C", str(root)])
        assert done.exit_code == 0, done.output
        return done.stdout

    tm("spec", "add", "Spec", "--slug", "S1")
    tm("plan", "add", "Plan", "--spec", "S1", "--slug", "P1")
    tm("task", "add", "Task", "--plan", "S1-P1", "--slug", "T1")
    tm("task", "condition", "add", "S1-P1-T1", "--needs", "up", "--command", "true", "--stage",
       "merge")  # fmt: skip
    tm("decision", "add", "Hold it?", "--slug", "hold", "--blocks-merge", "S1-P1-T1")
    finding = {"number": 1, "source": "merge", "severity": "blocking", "at": "merge", "breaks": "b"}
    seed_import(
        root, {"plans": [{"id": "S1-P1", "tasks": [{"id": "S1-P1-T1", "findings": [finding]}]}]}
    )
    at = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    part = PhasePart(name="after_merge", started_at=at, seconds=1.0, ok=True)
    phase = JobPhase(step="merge", started_at=at, ended_at=at, outcome="succeeded", parts=[part])
    jobs = JobRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="S1-P1-T1",
            repo="core",
            target="main",
            state=JobState.SUCCEEDED,
            step="merge",
            started_at=at,
            ended_at=at,
            phases=[phase],
        )
    )
    return {
        "S1": tm("task", "get", "S1", "--json"),
        "S1-P1": tm("task", "get", "S1-P1", "--json"),
        "S1-P1-T1": tm("task", "get", "S1-P1-T1", "--json"),
        "decision-hold": tm("decision", "get", "decision-hold", "--json"),
    }


def test_no_json_body_or_live_op_key_says_land(fresh_estate: Path) -> None:
    printed = _estate(fresh_estate)
    with TestClient(create_app(fresh_estate)) as client:
        document = client.get("/api/estate").json()
        bodies = {i: client.get(f"/api/nodes/{i}").json() for i in printed}
    index = live._index(document)
    ops = [
        *live._diff(live._NOTHING, index, document["meta"]),
        *live._diff(index, live._NOTHING, {}),
    ]

    names = [
        *(k for i, out in printed.items() for k in _keys(json.loads(out), f"get {i}")),
        *_keys(document, "estate"),
        *(k for i, body in bodies.items() for k in _keys(body, f"body {i}")),
        *(f"op {o['op']} {o.get('kind', '')}" for o in ops),
        *(k for o in ops for k in _keys(o, "op")),
    ]

    assert landed(names) == []
    assert {"estate.merges[].phases[].parts[].name", "estate.decisions[].merge"} <= set(names)
    assert {"op merge ", "op drop merge", "get decision-hold.merge_blocked"} <= set(names)


def _module_of(path: Path) -> str:
    return ".".join(path.relative_to(SRC.parent).with_suffix("").parts)


def _frontmatter(node: ast.AST) -> bool:
    return bool(re.search(r"frontmatter\w*$", ast.unparse(node)))


def _read_key(node: ast.AST) -> str | None:
    """The literal key `node` reads off a frontmatter mapping, if it reads one."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"get", "pop", "setdefault"}
        and _frontmatter(node.func.value)
        and node.args
        and isinstance(node.args[0], ast.Constant)
    ):
        return str(node.args[0].value)
    if isinstance(node, ast.Subscript) and _frontmatter(node.value):
        key = node.slice
        return str(key.value) if isinstance(key, ast.Constant) else None
    if (
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Constant)
        and any(isinstance(op, ast.In | ast.NotIn) for op in node.ops)
        and any(_frontmatter(c) for c in node.comparators)
    ):
        return str(node.left.value)
    return None


def _frontmatter_reads(tree: ast.AST, module: str) -> Iterator[tuple[str, str, str]]:
    """Each `(module, symbol, key)`: a frontmatter key read inside the top-level symbol."""
    for top in ast.iter_child_nodes(tree):
        symbol = getattr(top, "name", "")
        for node in ast.walk(top):
            if (key := _read_key(node)) is not None:
                yield module, symbol, key


def _all_frontmatter_reads() -> list[tuple[str, str, str]]:
    return [
        read
        for path in sorted(SRC.rglob("*.py"))
        for read in _frontmatter_reads(ast.parse(path.read_text()), _module_of(path))
    ]


def test_no_frontmatter_or_import_key_tm_reads_says_land() -> None:
    reads = _all_frontmatter_reads()
    keys = [key for module, symbol, key in reads if (module, symbol) not in EXEMPT_SYMBOLS]
    imported = [
        *BulkImporter.DOCUMENT_KEYS,
        *BulkImporter.NODE_KEYS,
        *BulkImporter.VERIFICATION_KEYS,
        *BulkImporter.CONDITION_KEYS,
    ]

    assert landed(keys + imported) == []
    assert {"merge_on", "declared_files"} <= set(keys)
    assert "merge_order" in imported


@pytest.mark.parametrize(("module", "symbol"), sorted(EXEMPT_SYMBOLS))
def test_each_exempt_symbol_still_reads_the_old_key(module: str, symbol: str) -> None:
    assert callable(getattr(importlib.import_module(module), symbol, None))
    read = [k for m, s, k in _all_frontmatter_reads() if (m, s) == (module, symbol)]
    assert landed(read), f"{module}:{symbol} reads no old key: drop its exemption"


@pytest.mark.parametrize("path", TEXTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_guide_skill_or_command_says_land(path: Path) -> None:
    text = path.read_text()
    for where, fragment in EXEMPT_TEXT:
        if path == ROOT / where:
            text = text.replace(fragment, "")
    found = [
        f"{n}: {line.strip()[:100]}"
        for n, line in enumerate(text.splitlines(), 1)
        if land_words(line)
    ]
    assert found == []


def test_the_texts_are_read() -> None:
    assert {p.parent.name for p in TEXTS} >= {"guides", "commands", "agents", "plan"}


@pytest.mark.parametrize(("where", "fragment"), sorted(EXEMPT_TEXT))
def test_each_exempt_text_still_holds_its_old_wording(where: str, fragment: str) -> None:
    text = (ROOT / where).read_text()
    assert fragment in text
    assert land_words(fragment)
