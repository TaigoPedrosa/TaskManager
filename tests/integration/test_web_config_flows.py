"""The settings routes, driven through the real app and the real CLI."""

import hashlib
import json
import sqlite3
import subprocess
from collections.abc import Generator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from fastapi.testclient import TestClient
from support.closing import closed_with_test
from support.repos import copy_repo
from typer.testing import CliRunner

from taskmanager.cli.common import _claims
from taskmanager.cli.main import app
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.monitor import Monitor
from taskmanager.web.app import create_app

runner = CliRunner()
JSON = {"Content-Type": "application/json"}


class Clock:
    def now(self) -> datetime:
        return datetime(2030, 1, 1, tzinfo=UTC)

    def sleep(self, seconds: float) -> None:
        pass


def tm(root: Path, *args: str, ok: bool = True) -> Result:
    res = runner.invoke(app, [*args, "-C", str(root)])
    assert (res.exit_code == 0) == ok, res.output
    return res


def config_rows(root: Path) -> list[tuple[str, str, str, dict[str, Any]]]:
    with closing(sqlite3.connect(root / ".taskmanager" / "audit.db")) as conn:
        rows = conn.execute(
            "SELECT command, actor_id, target_id, payload_json FROM ledger_events "
            "WHERE command LIKE 'config %' ORDER BY id"
        ).fetchall()
    return [(r[0], r[1], r[2], json.loads(r[3])) for r in rows]


@pytest.fixture
def root(estate: Path) -> Path:
    ConfigStore(estate).path.unlink(missing_ok=True)
    with closing(sqlite3.connect(estate / ".taskmanager" / "audit.db")) as conn, conn:
        conn.execute("DELETE FROM ledger_events WHERE command LIKE 'config %'")
    return estate


@pytest.fixture
def client(root: Path) -> Generator[TestClient]:
    with TestClient(create_app(root), raise_server_exceptions=False) as found:
        yield found


def file_bytes(root: Path) -> bytes:
    path = ConfigStore(root).path
    return path.read_bytes() if path.exists() else b""


def test_the_document_holds_the_stored_keys_the_editable_ones_and_the_files_hash(
    root: Path, client: TestClient
) -> None:
    tm(root, "config", "set", "dispatch.slots", "12")
    tm(root, "config", "set", "repos.core.gates.main.command", "make")
    tm(root, "config", "set", "repos.core.gates.main.budget", "200")
    body = client.get("/api/config").json()
    assert body["stored"] == {
        "dispatch.slots": 12,
        "repos": {"core": {"gates": {"main": {"command": "make", "budget": 200}}}},
    }
    assert "dispatch.max_light" not in body["stored"]
    assert {"dispatch.slots", "repos.core.gates.main.budget"} <= set(body["editable"])
    assert "repos.core.gates.main.command" not in body["editable"]
    assert body["repos"] == ["core"]
    assert body["hash"] == hashlib.sha256(file_bytes(root)).hexdigest()


def test_the_document_names_an_overriding_variable_and_never_its_value(
    root: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TM_WORKTREES", "/secret/place")
    response = client.get("/api/config")
    assert response.json()["env"] == {"worktree_dir": "TM_WORKTREES"}
    assert "/secret/place" not in response.text


def test_a_put_writes_the_key_and_the_row_the_cli_writes_and_monitor_reads_it(
    root: Path, client: TestClient
) -> None:
    tm(root, "config", "set", "dispatch.slots", "12")
    response = client.put(
        "/api/config/dispatch.wave_size", json={"value": "6"}, headers={**JSON, "x-tm-actor": "ana"}
    )
    assert response.status_code == 200
    assert response.json() == {"key": "dispatch.wave_size"}
    assert tm(root, "config", "get", "dispatch.wave_size").output.strip() == "6"
    cli_row, web_row = config_rows(root)
    assert web_row == ("config set", "ana", "config", {"key": "dispatch.wave_size"})
    assert (cli_row[0], cli_row[2], cli_row[3]) == (
        "config set",
        "config",
        {"key": "dispatch.slots"},
    )
    lines = Monitor(closed_with_test(_claims(root)), Clock(), lambda: 0).batch(0, None).lines
    assert "config set config key=dispatch.wave_size" in lines


def test_a_value_the_config_refuses_answers_with_the_clis_text_and_writes_nothing(
    root: Path, client: TestClient
) -> None:
    tm(root, "config", "set", "dispatch.slots", "12")
    before, rows = file_bytes(root), config_rows(root)
    refused = tm(root, "config", "set", "dispatch.wave_size", "13", ok=False)
    response = client.put("/api/config/dispatch.wave_size", json={"value": "13"}, headers=JSON)
    assert response.status_code == 400
    assert response.json()["detail"] in refused.output
    assert file_bytes(root) == before
    assert config_rows(root) == rows


@pytest.mark.parametrize(
    "key", ["repos.core.gates.main.command", "repos.other.default_branch", "worktree_dir"]
)
def test_a_key_the_browser_may_not_write_answers_403_and_writes_nothing(
    root: Path, client: TestClient, key: str
) -> None:
    tm(root, "config", "set", "repos.core.gates.main.command", "make")
    before, rows = file_bytes(root), config_rows(root)
    assert client.put(f"/api/config/{key}", json={"value": "x"}, headers=JSON).status_code == 403
    assert client.delete(f"/api/config/{key}", headers=JSON).status_code == 403
    assert file_bytes(root) == before
    assert config_rows(root) == rows


def test_a_delete_unsets_the_key_and_writes_a_config_unset_row(
    root: Path, client: TestClient
) -> None:
    tm(root, "config", "set", "dispatch.wave_size", "6")
    response = client.delete("/api/config/dispatch.wave_size", headers=JSON)
    assert response.json() == {"key": "dispatch.wave_size"}
    assert "dispatch.wave_size" not in client.get("/api/config").json()["stored"]
    assert config_rows(root)[-1][0::3] == ("config unset", {"key": "dispatch.wave_size"})


def test_a_file_that_does_not_parse_answers_400_with_the_error(
    root: Path, client: TestClient
) -> None:
    ConfigStore(root).path.write_text("a: [")
    response = client.get("/api/config")
    assert response.status_code == 400
    assert "is not valid YAML" in response.json()["detail"]


def test_a_failed_file_write_answers_500_and_writes_no_row(
    root: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(self: ConfigStore, flat: dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ConfigStore, "_write", fail)
    response = client.put("/api/config/dispatch.wave_size", json={"value": "6"}, headers=JSON)
    assert response.status_code == 500
    assert config_rows(root) == []


def test_a_cross_origin_put_is_refused_and_writes_nothing(root: Path, client: TestClient) -> None:
    response = client.put(
        "/api/config/dispatch.wave_size",
        json={"value": "6"},
        headers={**JSON, "Origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert file_bytes(root) == b""
    assert config_rows(root) == []


def test_a_browser_write_of_a_gate_junit_glob_is_refused(root: Path, client: TestClient) -> None:
    tm(root, "config", "set", "repos.core.gates.main.command", "make")
    before, rows = file_bytes(root), config_rows(root)
    key = "repos.core.gates.main.junit"
    assert key not in client.get("/api/config").json()["editable"]
    put = client.put(f"/api/config/{key}", json={"value": "/home/**/*"}, headers=JSON)
    assert put.status_code == 403
    assert file_bytes(root) == before
    assert config_rows(root) == rows


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_a_config_write_while_the_file_does_not_parse_answers_400_with_the_parse_error(
    root: Path, client: TestClient, method: str
) -> None:
    ConfigStore(root).path.write_text("a: [")
    response = client.request(
        method, "/api/config/dispatch.wave_size", json={"value": "6"}, headers=JSON
    )
    assert response.status_code == 400
    assert "is not valid YAML" in response.json()["detail"]
    assert config_rows(root) == []


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def fork_develop_from_main(clone: Path) -> None:
    """`develop` and `main`, each one commit past where they forked; with no remote configured
    for the repository, its default branch is read from the local branch."""
    for branch in ("develop", "main"):
        sha = git(clone, "commit-tree", "main^{tree}", "-p", "main", "-m", branch)
        git(clone, "update-ref", f"refs/heads/{branch}", sha)


def test_a_default_branch_move_the_estate_refuses_answers_409(
    root: Path, client: TestClient
) -> None:
    fork_develop_from_main(copy_repo(root / "core.git", root / "core"))
    tm(root, "config", "set", "repos.core.default_branch", "main")
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(
        root,
        "task",
        "add",
        "a",
        "--plan",
        "S1-P1",
        "--slug",
        "a",
        "--repo",
        "core",
        "--merge",
        "spec",
    )
    git(root / "core", "branch", "--no-track", "tm/S1-P1-a", "main")
    before, rows = file_bytes(root), config_rows(root)
    response = client.put(
        "/api/config/repos.core.default_branch", json={"value": "develop"}, headers=JSON
    )
    assert response.status_code == 409
    assert "S1-P1-a: its branch exists and was not cut from develop" in response.json()["detail"]
    assert file_bytes(root) == before
    assert config_rows(root) == rows
