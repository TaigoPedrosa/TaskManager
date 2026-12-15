"""Lock keys through the CLI on one estate: `tm import` and `tm task update` refuse a list the key
grammar does not read, writing nothing, and `tm task get` and `tm next` print both lists as
written, the node's lock set and its domain."""

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from support.published import publish
from typer.testing import CliRunner

from integration.flow_estate import copied
from taskmanager.cli.main import app

DECLARED = ["src/conf.py::Config.retries", "docs/guide.md#Use"]
SHARED = ["src/conf.py::Config"]


def _task(task_id: str, frontmatter: dict[str, Any]) -> dict[str, Any]:
    return {"id": task_id, "title": task_id, "target_repo": "core", "frontmatter": frontmatter}


def _document(*tasks: dict[str, Any]) -> str:
    return json.dumps(
        {
            "spec": {"id": "S", "title": "S"},
            "plans": [{"id": "S-P", "title": "S-P", "tasks": tasks}],
        }
    )


def _tm(root: Path, *args: str, stdin: str | None = None) -> Result:
    return CliRunner().invoke(app, [*args, "-C", str(root)], input=stdin)


def _build(root: Path) -> None:
    publish(
        root / "core",
        {"src/conf.py": "class Config:\n    pass\n", "docs/guide.md": "# Use\n"},
    )
    done = _tm(
        root,
        "import",
        stdin=_document(
            _task("T", {"declared_files": DECLARED, "shared_files": SHARED}),
            _task("U", {"declared_files": ["u.py"]}),
        ),
    )
    assert done.exit_code == 0, done.output


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return copied("lock-keys-cli", _build, tmp_path_factory.mktemp("keys") / "estate")


def _get(root: Path, task_id: str) -> dict[str, Any]:
    done = _tm(root, "task", "get", task_id, "--json")
    assert done.exit_code == 0, done.output
    found: dict[str, Any] = json.loads(done.stdout)
    return found


LOCKS = [
    {"key": "core:src/conf.py::Config.retries", "mode": "exclusive"},
    {"key": "core:docs/guide.md#Use", "mode": "exclusive"},
    {"key": "core:src/conf.py::Config", "mode": "shared"},
]


def test_task_get_prints_both_lists_as_written_the_lock_set_and_its_domain(root: Path) -> None:
    doc = _get(root, "T")

    assert (doc["declared_files"], doc["shared_files"]) == (DECLARED, SHARED)
    assert doc["locks"][:3] == LOCKS
    assert doc["lock_domain"] == "S-P"


def test_next_prints_the_same_keys_locks_and_domain(root: Path) -> None:
    done = _tm(root, "next", "--json", "--limit", "10")
    assert done.exit_code == 0, done.output
    entry = next(t for t in json.loads(done.stdout) if t["task_id"] == "T")

    assert (entry["declared_files"], entry["shared_files"]) == (DECLARED, SHARED)
    assert entry["locks"][:3] == LOCKS
    assert entry["lock_domain"] == "S-P"


def _said(done: Result) -> str:
    return " ".join(done.output.split())


@pytest.mark.parametrize(
    ("frontmatter", "said"),
    [
        (
            {"declared_files": "a.py"},
            "declared_files is a YAML list of lock key strings, got 'a.py'",
        ),
        ({"files": ["a.py"]}, "the files key is refused"),
        (
            {"declared_files": ["/abs/a.py"]},
            "lock key '/abs/a.py' is refused: the path is absolute",
        ),
        ({"shared_files": ["notes.txt::X"]}, "lock key 'notes.txt::X' is refused"),
        (
            {"declared_files": ["a.py"], "shared_files": ["a.py"]},
            "a.py is in both declared_files and shared_files: list it in one of them",
        ),
    ],
)
def test_import_refuses_a_key_list_the_grammar_does_not_read_and_writes_nothing(
    root: Path, frontmatter: dict[str, Any], said: str
) -> None:
    done = _tm(root, "import", stdin=_document(_task("BAD", frontmatter)))

    assert done.exit_code != 0
    assert f"import refused, nothing written: stdin: BAD: {said}" in _said(done)
    assert _tm(root, "task", "get", "BAD", "--json").exit_code != 0


@pytest.mark.parametrize(
    ("assignment", "said"),
    [
        ('shared_files="u.py"', "shared_files is a YAML list of lock key strings, got 'u.py'"),
        (
            'declared_files=["src/../u.py"]',
            "lock key 'src/../u.py' is refused: the path holds an empty, '.' or '..' segment",
        ),
        ('files=["u.py"]', "the files key is refused"),
        (
            'shared_files=["u.py"]',
            "u.py is in both declared_files and shared_files: list it in one",
        ),
    ],
)
def test_update_refuses_a_key_list_the_grammar_does_not_read_and_changes_nothing(
    root: Path, assignment: str, said: str
) -> None:
    done = _tm(root, "task", "update", "U", "--set", assignment)

    assert done.exit_code != 0
    assert said in _said(done)
    doc = _get(root, "U")
    assert (doc["declared_files"], doc["shared_files"]) == (["u.py"], [])


def test_task_add_refuses_a_key_list_the_grammar_does_not_read_and_adds_nothing(
    root: Path,
) -> None:
    done = _tm(
        root, "task", "add", "Bad", "--plan", "S-P", "--slug", "bad", "--set", 'shared_files="x.py"'
    )

    assert done.exit_code != 0
    assert "shared_files is a YAML list of lock key strings, got 'x.py'" in _said(done)
    assert _tm(root, "task", "get", "S-P-bad", "--json").exit_code != 0
