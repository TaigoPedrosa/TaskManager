import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from support.estates import init_estate
from support.schemas import without_step
from test_state_migration_10 import schema_9_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.state_registry import applied_through
from taskmanager.engine import stores
from taskmanager.engine.archive import ARCHIVE_FILE, archive_path
from taskmanager.engine.stores import Store
from taskmanager.web.app import create_app

STEP = "0005_merge_words"
BRANCH = "release/0.4"
runner = CliRunner()


def invoke(*args: str, stdin: str | None = None) -> tuple[int, str]:
    done = runner.invoke(app, list(args), input=stdin, env={"COLUMNS": "300"})
    return done.exit_code, " ".join(done.output.split())


def task_get(root: Path, node_id: str) -> dict[str, Any]:
    done = runner.invoke(app, ["task", "get", node_id, "--yaml", "-C", str(root)])
    assert done.exit_code == 0, done.output
    return dict(yaml.safe_load(done.output))


def stored(root: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as conn:
        return conn.execute(sql).fetchall()


@pytest.fixture
def repo(estate: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(estate)], check=True)
    return estate


def spec_with_keys(root: Path) -> None:
    assert invoke("spec", "add", "S", "--slug", "S", "--merge-on", BRANCH, "-C", str(root))[0] == 0
    assert invoke("plan", "add", "P", "--spec", "S", "--slug", "P", "-C", str(root))[0] == 0
    code, output = invoke("task", "update", "S-P", "--merge-order", ".", "-C", str(root))
    assert code == 0, output


def test_the_keys_read_the_same_through_the_cli_an_import_an_export_its_restore_and_the_web(
    repo: Path, tmp_path: Path
) -> None:
    spec_with_keys(repo)
    plan = task_get(repo, "S-P")
    assert plan["merge_order"] == ["."]
    assert plan["merges_on"] == BRANCH
    assert plan["merge_chain"] == ["S-P", "S"]
    assert task_get(repo, "S")["frontmatter"] == {"merge_on": BRANCH}

    imported = tmp_path / "imported"
    init_estate(imported)
    subprocess.run(["git", "init", "-q", str(imported)], check=True)
    document = {
        "spec": {"id": "S", "title": "S", "frontmatter": {"merge_on": BRANCH}},
        "plans": [{"id": "S-P", "title": "P", "merge_order": ["."]}],
    }
    code, output = invoke("import", "-C", str(imported), stdin=json.dumps(document))
    assert code == 0, output
    again = task_get(imported, "S-P")
    assert (again["merge_order"], again["merges_on"], again["merge_chain"]) == (
        plan["merge_order"],
        plan["merges_on"],
        plan["merge_chain"],
    )

    exported = tmp_path / "exported"
    assert invoke("export", str(exported), "-C", str(repo))[0] == 0
    (document_file,) = (f for f in exported.glob("*.json") if "S-P" in f.read_text())
    exported_plan = json.loads(document_file.read_text())["plans"][0]
    assert exported_plan["merge_order"] == ["."]
    assert "land_order" not in exported_plan
    restored = tmp_path / "restored"
    subprocess.run(["git", "init", "-q", str(restored)], check=True)
    assert invoke("restore", str(exported), "-C", str(restored))[0] == 0
    assert task_get(restored, "S-P")["merge_order"] == ["."]
    assert task_get(restored, "S-P")["merges_on"] == BRANCH

    with TestClient(create_app(repo)) as web:
        body = web.get("/api/nodes/S-P").json()["node"]
        assert (body["merge_order"], body["merge_chain"]) == (["."], ["S-P", "S"])
        assert web.patch("/api/nodes/S", json={"merge_on": "release/0.5"}).status_code == 200
        assert web.patch("/api/nodes/S-P", json={"merge_order": []}).status_code == 200
        assert web.get("/api/nodes/S-P").json()["node"]["merge_order"] == []


@pytest.mark.parametrize(
    "args",
    [
        ["spec", "add", "S", "--slug", "S", "--land-on", BRANCH],
        ["task", "update", "S-P", "--land-order", "."],
        ["task", "update", "S", "--set", "land_on=release/0.5"],
    ],
)
def test_an_old_spelling_given_as_input_is_refused_and_writes_nothing(
    repo: Path, args: list[str]
) -> None:
    spec_with_keys(repo)
    before = stored(repo, "SELECT id, frontmatter_json, merge_order FROM nodes ORDER BY id")

    code, output = invoke(*args, "-C", str(repo))

    assert code != 0, output
    assert stored(repo, "SELECT id, frontmatter_json, merge_order FROM nodes ORDER BY id") == before


def test_an_import_document_with_an_old_key_is_refused_as_any_unknown_key_is(repo: Path) -> None:
    old_order = {"plans": [{"id": "S-P", "title": "P", "land_order": ["."]}]}
    old_branch = {"spec": {"id": "S", "title": "S", "frontmatter": {"land_on": BRANCH}}}
    for document in (old_order, old_branch):
        code, output = invoke("import", "-C", str(repo), stdin=json.dumps(document))
        assert code != 0
        assert "land_" in output
        assert "merge_" not in output
    assert stored(repo, "SELECT id FROM nodes") == []


def test_the_web_write_api_reads_no_old_field_as_a_key(repo: Path) -> None:
    spec_with_keys(repo)
    with TestClient(create_app(repo)) as web:
        web.patch("/api/nodes/S", json={"land_on": "release/0.5"})
        web.patch("/api/nodes/S-P", json={"land_order": []})
        created = web.post("/api/specs", json={"title": "R", "slug": "R", "land_on": BRANCH})
    assert created.status_code == 201, created.text
    assert task_get(repo, "S")["frontmatter"] == {"merge_on": BRANCH}
    assert task_get(repo, "S-P")["merge_order"] == ["."]
    assert task_get(repo, "R")["frontmatter"] == {}


def test_the_migration_reads_the_new_names_where_an_estate_held_land_order_and_land_on(
    repo: Path,
) -> None:
    spec_with_keys(repo)
    db_file = repo / ".taskmanager" / "state.db"
    config = repo / ".taskmanager" / "config.yaml"
    config.write_text(yaml.safe_dump({"repos": {".": {"after_land": "echo {target}"}}}))
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, STEP)
        conn.commit()
        assert conn.execute("SELECT land_order FROM nodes WHERE id = 'S-P'").fetchone() == (
            '["."]',
        )
        assert conn.execute("SELECT frontmatter_json FROM nodes WHERE id = 'S'").fetchone() == (
            json.dumps({"land_on": BRANCH}),
        )
        revs = conn.execute("SELECT id, rev FROM nodes ORDER BY id").fetchall()

    code, output = invoke("db", "migrate", "-C", str(repo))

    assert code == 0, output
    with closing(sqlite3.connect(db_file)) as conn:
        assert applied_through(conn, STEP)
        assert conn.execute("SELECT merge_order FROM nodes WHERE id = 'S-P'").fetchone() == (
            '["."]',
        )
        assert conn.execute("SELECT frontmatter_json FROM nodes WHERE id = 'S'").fetchone() == (
            json.dumps({"merge_on": BRANCH}),
        )
        assert conn.execute(
            "SELECT node_id FROM nodes_fts WHERE frontmatter_text LIKE '%merge_on%'"
        ).fetchall() == [("S",)]
        assert conn.execute("SELECT id, rev FROM nodes ORDER BY id").fetchall() == revs
    assert task_get(repo, "S")["merges_on"] == BRANCH
    assert yaml.safe_load(config.read_text()) == {"repos": {".": {"after_merge": "echo {target}"}}}
    assert yaml.safe_load(config.with_name("config.yaml.bak").read_text()) == {
        "repos": {".": {"after_land": "echo {target}"}}
    }


def test_a_refused_migrate_leaves_the_config_unwritten(repo: Path) -> None:
    spec_with_keys(repo)
    db_file = repo / ".taskmanager" / "state.db"
    config = repo / ".taskmanager" / "config.yaml"
    config.write_text(yaml.safe_dump({"repos": {".": {"after_land": "echo {target}"}}}))
    before = config.read_text()
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, STEP)
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, branch_name, last_heartbeat, "
            "ttl_seconds, action, token) VALUES ('S-P', 'a', 's', 'tm/S-P', "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'), 300, 'merge', 't')"
        )
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, heartbeat) "
            "VALUES ('J1', 'land', 'S-P', 'core', 'main', 'running', datetime('now'))"
        )
        conn.commit()

    code, output = invoke("db", "migrate", "-C", str(repo))

    assert code == 1, output
    assert config.read_text() == before
    assert not config.with_name("config.yaml.bak").exists()


def test_a_schema_9_estate_with_after_land_migrates(tmp_path: Path) -> None:
    schema_9_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(
        yaml.safe_dump(
            {"models": {"default": "claude-sonnet-5-5"}, "repos": {".": {"after_land": "echo"}}}
        )
    )

    code, output = invoke("db", "migrate", "-C", str(tmp_path))

    assert code == 0, output
    assert yaml.safe_load(config.read_text()) == {
        "models": {"default": "standard"},
        "repos": {".": {"after_merge": "echo"}},
    }
    assert yaml.safe_load(config.with_name("config.yaml.bak").read_text()) == {
        "models": {"default": "standard"},
        "repos": {".": {"after_land": "echo"}},
    }


def write_old_export(directory: Path, version: int) -> None:
    directory.mkdir()
    (directory / "_format.json").write_text(
        json.dumps({"format": "tm-lifecycle", "version": version})
    )
    (directory / "_config.json").write_text(
        json.dumps({"repos": {".": {"after_land": "echo {target}"}}})
    )
    spec = {"id": "S", "kind": "spec", "title": "S", "frontmatter": {"land_on": BRANCH}}
    plan = {"id": "S-P", "kind": "plan", "title": "P", "land_order": ["."]}
    (directory / "S.json").write_text(json.dumps({"spec": spec, "plans": [plan]}))


def test_a_restore_of_the_format_before_maps_the_old_keys_and_the_hook(
    repo: Path, tmp_path: Path
) -> None:
    write_old_export(tmp_path / "old", 8)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    subprocess.run(["git", "init", "-q", str(fresh)], check=True)

    code, output = invoke("restore", str(tmp_path / "old"), "-C", str(fresh))

    assert code == 0, output
    assert task_get(fresh, "S-P")["merge_order"] == ["."]
    assert task_get(fresh, "S")["frontmatter"] == {"merge_on": BRANCH}
    assert task_get(fresh, "S-P")["merges_on"] == BRANCH
    stored_config = yaml.safe_load((fresh / ".taskmanager" / "config.yaml").read_text())
    assert stored_config["repos"]["."] == {"after_merge": "echo {target}"}


def test_a_restored_older_archive_holds_its_keys_under_the_new_names(
    repo: Path, tmp_path: Path
) -> None:
    spec_with_keys(repo)
    assert invoke("spec", "add", "T", "--slug", "T", "-C", str(repo))[0] == 0
    stores.ensure(repo, Store.archive)
    archive = archive_path(repo)
    with closing(sqlite3.connect(archive)) as conn:
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status, frontmatter_json, merge_order) VALUES "
            "('OLD', 'plan', 'old', 'DONE', ?, '[\".\"]')",
            (json.dumps({"merge_on": BRANCH}),),
        )
        without_step(conn, STEP)
        conn.commit()
        assert conn.execute("SELECT land_order FROM nodes WHERE id = 'OLD'").fetchone() == (
            '["."]',
        )
    old = tmp_path / "old"
    old.mkdir()
    (old / "_format.json").write_text(json.dumps({"format": "tm-lifecycle", "version": 8}))
    shutil.copyfile(archive, old / ARCHIVE_FILE)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = invoke("restore", str(old), "-C", str(fresh))

    assert code == 0, output
    with closing(sqlite3.connect(archive_path(fresh))) as conn:
        ((order, frontmatter),) = conn.execute(
            "SELECT merge_order, frontmatter_json FROM nodes"
        ).fetchall()
    assert (order, json.loads(frontmatter)) == ('["."]', {"merge_on": BRANCH})
