import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from lifecycle_estate import add, make_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.status import Action
from taskmanager.engine import claims as claims_module
from taskmanager.engine.claims import Claims, CodegraphUnavailable
from taskmanager.engine.config import ConfigError, ConfigStore, Gate, ProjectConfig, RepoConfig
from taskmanager.engine.verification import run_in_group

# Logs each call to $CODEGRAPH_LOG. `init` waits $INIT_DELAY seconds then indexes its target;
# $BLOCK names the command that never returns; $GRANDCHILD_PID is where a blocking command
# records a long-sleeping child it leaves holding the output pipes.
STUB = """
import os, subprocess, sys, time
from pathlib import Path

cmd = sys.argv[1]
with open(os.environ["CODEGRAPH_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if os.environ.get("BLOCK") == cmd:
    pid_file = os.environ.get("GRANDCHILD_PID")
    if pid_file:
        Path(pid_file).write_text(str(subprocess.Popen(["sleep", "15"]).pid))
    time.sleep(12)
if cmd == "init":
    time.sleep(float(os.environ.get("INIT_DELAY", "0")))
    target = Path(sys.argv[-1]) / ".codegraph"
    target.mkdir(exist_ok=True)
    import sqlite3
    sqlite3.connect(target / "codegraph.db").execute("CREATE TABLE t (x)").connection.close()
"""


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "codegraph"
    stub.write_text(f"#!{sys.executable}\n{STUB}", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEGRAPH_LOG", str(tmp_path / "codegraph.log"))
    return tmp_path / "codegraph.log"


def calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def estate(tmp_path: Path, **repo: object) -> Claims:
    api = RepoConfig(push=True, gates={"main": Gate(command="true")}, **repo)  # type: ignore[arg-type]
    claims = make_estate(tmp_path, config=ProjectConfig(repos={"api": api}))
    add(claims, "T1", files=["src/a.py"])
    return claims


def claim(claims: Claims) -> list[str]:
    started = claims.start("T1", "agent-1", "s1", worktree_dir=claims.root / "api" / ".wt")
    assert started.action == Action.IMPLEMENT
    assert claims.runtime.get_lease("T1") is not None
    return started.codegraph


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not alive(pid)


def test_the_codegraph_key_is_accepted_per_repository_and_a_non_boolean_is_refused(
    tmp_path: Path,
) -> None:
    store = ConfigStore(make_estate(tmp_path).root)

    store.set("repos.api.codegraph", "false")

    assert store.project().repo("api").codegraph is False
    assert store.project().repo("web").codegraph is True
    with pytest.raises(ConfigError):
        store.set("repos.api.codegraph", "sometimes")


def test_a_repository_with_codegraph_false_is_claimed_without_one_codegraph_call(
    tmp_path: Path, log: Path
) -> None:
    claims = estate(tmp_path, codegraph=False)

    assert claim(claims) == []
    assert calls(log) == []


def test_a_repository_with_codegraph_unset_is_claimed_with_codegraph_calls(
    tmp_path: Path, log: Path
) -> None:
    claims = estate(tmp_path)

    lines = claim(claims)

    assert lines
    assert calls(log)[0].startswith("init -y ")


def test_a_claim_whose_codegraph_blocks_returns_granted_inside_one_budget(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    monkeypatch.setenv("BLOCK", "init")
    monkeypatch.setattr(claims_module, "CODEGRAPH_BUDGET", 1)
    monkeypatch.setattr(claims_module, "CODEGRAPH_INIT_TIMEOUT", 600)

    began = time.monotonic()
    lines = claim(claims)

    assert time.monotonic() - began < 8
    assert len(lines) == 1
    assert lines[0].startswith("unavailable (init timed out after ")
    assert lines[0].endswith(" s)")


def test_the_budget_is_one_deadline_across_init_and_sync_not_a_timeout_per_call(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    monkeypatch.setenv("INIT_DELAY", "1.5")
    monkeypatch.setenv("BLOCK", "sync")
    monkeypatch.setattr(claims_module, "CODEGRAPH_BUDGET", 2.5)
    monkeypatch.setattr(claims_module, "CODEGRAPH_TIMEOUT", 600)

    began = time.monotonic()
    lines = claim(claims)

    assert time.monotonic() - began < 8
    assert len(lines) == 1
    assert lines[0].startswith("unavailable (sync timed out after ")
    assert 0.5 < float(lines[0].split("after ")[1].split(" s")[0]) < 1.1


def test_an_unavailable_line_quotes_no_command_and_lists_no_argv(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    monkeypatch.setenv("BLOCK", "init")
    monkeypatch.setattr(claims_module, "CODEGRAPH_BUDGET", 0.5)

    (line,) = claim(claims)

    assert not {"'", '"', "[", "]", "`"} & set(line)
    assert "codegraph" not in line


def test_a_timed_out_codegraph_call_leaves_no_process_of_its_group(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    monkeypatch.setenv("BLOCK", "init")
    monkeypatch.setenv("GRANDCHILD_PID", str(pid_file))

    began = time.monotonic()
    with pytest.raises(CodegraphUnavailable):
        claims_module._codegraph("init", deadline=time.monotonic() + 1)

    assert time.monotonic() - began < 8
    assert gone(int(pid_file.read_text()))


def test_run_in_group_kills_the_whole_group_on_timeout(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    monkeypatch.setenv("BLOCK", "query")
    monkeypatch.setenv("GRANDCHILD_PID", str(pid_file))

    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_group(["codegraph", "query"], 1)

    assert time.monotonic() - began < 8
    assert gone(int(pid_file.read_text()))


def test_task_get_prints_the_lease_with_the_repositories_bases_and_remotes_of_its_claim(
    tmp_path: Path, log: Path
) -> None:
    claims = estate(tmp_path, codegraph=False)
    claim(claims)

    got = CliRunner().invoke(
        cli_app,
        ["task", "get", "T1", "--json", "--fields", "lease", "-C", str(claims.root)],
    )

    lease = json.loads(got.output)["lease"]
    assert (lease["agent_id"], lease["action"], lease["branch_name"]) == (
        "agent-1",
        "implement",
        "tm/T1",
    )
    assert lease["repos"] == ["api"]
    assert lease["bases"] == {"api": "main"}
    assert lease["remotes"] == {"api": "origin"}
