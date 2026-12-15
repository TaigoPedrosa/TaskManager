"""A path a filesystem allows is a whole-file key, and a stored key the grammar refuses stops only
the claim and the import that check it: every read of the other nodes still answers, and
`tm db migrate` writes the forms that name one file the same way."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from support.published import publish
from typer.testing import CliRunner

from integration.flow_estate import copied
from taskmanager.cli.main import app

ODD = ["app/[id]/page.tsx", "docs/a b.txt", "d#x/f.txt", "src/{a,b}.py"]


def _tm(root: Path, *args: str, stdin: str | None = None) -> Result:
    return CliRunner().invoke(app, [*args, "-C", str(root)], input=stdin)


def _task(task_id: str, files: list[str]) -> dict[str, Any]:
    return {
        "id": task_id,
        "title": task_id,
        "target_repo": "core",
        "frontmatter": {"declared_files": files},
    }


def _build(root: Path) -> None:
    publish(root / "core", {"README.md": "r\n"})
    document = {
        "spec": {"id": "S", "title": "S"},
        "plans": [
            {
                "id": "S-P",
                "title": "S-P",
                "tasks": [_task("ODD", ODD), _task("OLD", ["old.py"]), _task("OK", ["ok.py"])],
            }
        ],
    }
    assert _tm(root, "import", stdin=json.dumps(document)).exit_code == 0


@pytest.fixture
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return copied("odd-key-paths", _build, tmp_path_factory.mktemp("odd") / "estate")


def _state(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(root / ".taskmanager" / "state.db")


def _written_before_the_grammar(root: Path, verified: bool = True) -> None:
    conn = _state(root)
    try:
        conn.execute(
            "UPDATE nodes SET frontmatter_json = ? WHERE id = 'OLD'",
            (json.dumps({"declared_files": ["./old.py", "a//b.py"]}),),
        )
        if verified:
            conn.execute(
                "INSERT INTO node_verifications (node_id, verification_type, target_path) "
                "VALUES ('OLD', 'file_exists', './v.py')"
            )
        conn.commit()
    finally:
        conn.close()


def test_each_odd_path_is_a_whole_file_key_the_node_reads_back(root: Path) -> None:
    done = _tm(root, "task", "get", "ODD", "--json")

    assert done.exit_code == 0, done.output
    held = [lock["key"] for lock in json.loads(done.stdout)["locks"]]
    assert [key for key in held if not key.endswith(".absent")] == [f"core:{p}" for p in ODD]


def test_a_stored_key_the_grammar_refuses_stops_no_read_of_any_node(root: Path) -> None:
    _written_before_the_grammar(root)

    for args in (("task", "list"), ("task", "get", "OK"), ("task", "get", "OLD"), ("next",)):
        done = _tm(root, *args)
        assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    done = _tm(root, "wave", "discover", "--session", "s")
    assert done.exit_code == 0, done.output


def test_the_claim_of_that_node_is_refused_naming_its_key(root: Path) -> None:
    _written_before_the_grammar(root, verified=False)

    done = _tm(root, "task", "start", "OLD", "--agent", "a", "--session", "s")

    assert done.exit_code != 0
    assert "OLD" in done.output and "./old.py" in done.output
    assert "Traceback" not in done.output


def test_tm_db_migrate_writes_each_stored_key_as_the_plain_path(root: Path) -> None:
    _written_before_the_grammar(root)
    conn = _state(root)
    try:
        conn.execute("DELETE FROM state_steps_applied WHERE name = '0004_normal_key_paths'")
        conn.commit()
    finally:
        conn.close()

    assert _tm(root, "db", "migrate").exit_code == 0

    conn = _state(root)
    try:
        frontmatter = conn.execute("SELECT frontmatter_json FROM nodes WHERE id = 'OLD'").fetchone()
        verified = conn.execute(
            "SELECT target_path FROM node_verifications WHERE node_id = 'OLD' "
            "AND verification_type = 'file_exists'"
        ).fetchall()
    finally:
        conn.close()
    assert json.loads(frontmatter[0])["declared_files"] == ["old.py", "a/b.py"]
    assert verified == [("v.py",)]
    assert _tm(root, "task", "get", "OLD", "--json").exit_code == 0


def test_a_verification_path_the_grammar_refuses_is_refused_not_a_traceback(root: Path) -> None:
    done = _tm(root, "verify", "add", "OK", "--type", "file_exists", "--target", "../x.py")

    assert done.exit_code != 0
    assert "Traceback" not in done.output
    assert "../x.py" in done.output
    assert _tm(root, "task", "get", "OK", "--json").exit_code == 0
