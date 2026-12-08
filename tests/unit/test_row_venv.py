import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from support.clock import FakeClock
from support.repos import copy_repo, git

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.engine import verification
from taskmanager.engine.row_venv import prepare, row_env
from taskmanager.engine.verification import VerificationEngine

# Stands in for uv: `sync` logs its call and writes the venv directory, anything else exits 0.
UV = """#!/bin/sh
if [ "$1" = sync ]; then
  echo "sync $* $UV_PROJECT_ENVIRONMENT $UV_COMPILE_BYTECODE" >> "$UV_LOG"
  [ -n "$UV_SYNC_FAILS" ] && exit 3
  mkdir -p "$UV_PROJECT_ENVIRONMENT"
fi
exit 0
"""

SHOW = 'echo "${UV_PROJECT_ENVIRONMENT:-unset} ${UV_NO_SYNC:-unset}"'


def row(node: str, command: str = SHOW, tree: bool = False) -> NodeVerification:
    return NodeVerification(
        node_id=node,
        verification_type=VerificationType.TEST_COMMAND,
        target_path=f"row-{node}",
        expected_pattern=command,
        codegraph_query_json='{"tree": true}' if tree else None,
    )


@pytest.fixture
def uv_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text(UV)
    (bin_dir / "uv").chmod(0o755)
    log = tmp_path / "uv.log"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("UV_LOG", str(log))
    return log


@pytest.fixture
def app(estate: Path, tmp_path: Path) -> Path:
    repo = copy_repo(tmp_path / "app-origin.git", estate / "app")
    (repo / "pyproject.toml").write_text("[project]\nname = 'app'\nversion = '0'\n")
    (repo / "uv.lock").write_text("version = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "uv project")
    return repo


def sync_calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def venv_dirs() -> set[str]:
    return {p.name for p in Path(tempfile.gettempdir()).glob("tm-row-venv-*")}


def test_two_rows_at_one_commit_share_one_synced_venv_removed_afterwards(
    estate: Path, app: Path, uv_log: Path
) -> None:
    sha = git(app, "rev-parse", "HEAD")
    before = venv_dirs()

    done = VerificationEngine(estate).verify_all(
        [row("A"), row("B")], {"A": "app", "B": "app"}, ref=sha, jobs=2
    )

    calls = sync_calls(uv_log)
    assert len(calls) == 1
    assert calls[0].startswith("sync sync --frozen --quiet ")
    assert calls[0].endswith(" 1")
    venv = done[0].message.split()[0]
    assert [r.message for r in done] == [f"{venv} 1", f"{venv} 1"]
    assert venv_dirs() == before
    assert not Path(venv).exists()


def test_rows_at_two_commits_get_two_venvs(estate: Path, app: Path, uv_log: Path) -> None:
    first = git(app, "rev-parse", "HEAD")
    (app / "more.txt").write_text("more\n")
    git(app, "add", "-A")
    git(app, "commit", "-q", "-m", "more")
    second = git(app, "rev-parse", "HEAD")
    rows = [row("A"), row("B"), row("C"), row("D")]

    done = VerificationEngine(estate).verify_all(
        rows,
        {n: "app" for n in "ABCD"},
        ref_for_node={"A": first, "B": first, "C": second, "D": second},
        jobs=2,
    )

    assert len(sync_calls(uv_log)) == 2
    venvs = [r.message.split()[0] for r in done]
    assert venvs[0] == venvs[1] != venvs[2] == venvs[3]


def test_a_single_row_runs_with_neither_variable(estate: Path, app: Path, uv_log: Path) -> None:
    sha = git(app, "rev-parse", "HEAD")

    done = VerificationEngine(estate).verify_all([row("A")], {"A": "app"}, ref=sha)

    assert [r.message for r in done] == ["unset unset"]
    assert sync_calls(uv_log) == []


def test_a_commit_without_uv_lock_runs_its_rows_with_neither_variable(
    estate: Path, app: Path, uv_log: Path
) -> None:
    git(app, "rm", "-q", "uv.lock")
    git(app, "commit", "-q", "-m", "no lock")
    sha = git(app, "rev-parse", "HEAD")

    done = VerificationEngine(estate).verify_all(
        [row("A"), row("B")], {"A": "app", "B": "app"}, ref=sha, jobs=2
    )

    assert [(r.passed, r.message) for r in done] == [(True, "unset unset")] * 2
    assert sync_calls(uv_log) == []


def test_a_failed_sync_runs_its_rows_with_neither_variable(
    estate: Path, app: Path, uv_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_SYNC_FAILS", "1")
    sha = git(app, "rev-parse", "HEAD")

    done = VerificationEngine(estate).verify_all(
        [row("A"), row("B")], {"A": "app", "B": "app"}, ref=sha, jobs=2
    )

    assert len(sync_calls(uv_log)) == 1
    assert [(r.passed, r.message) for r in done] == [(True, "unset unset")] * 2


def test_prepare_returns_none_without_uv_on_path(
    app: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = git(app, "rev-parse", "HEAD")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    assert prepare(app, sha, tmp_path / "into", 60) is None


def test_prepare_returns_none_when_the_sync_outlasts_its_timeout(
    app: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "slow"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text("#!/bin/sh\nsleep 30\n")
    (bin_dir / "uv").chmod(0o755)
    sha = git(app, "rev-parse", "HEAD")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    assert prepare(app, sha, tmp_path / "into", 1) is None


def test_prepare_returns_none_for_a_sha_git_cannot_archive(
    app: Path, tmp_path: Path, uv_log: Path
) -> None:
    assert prepare(app, "0" * 40, tmp_path / "into", 60) is None


def test_prepare_returns_none_for_a_commit_with_no_files(
    app: Path, tmp_path: Path, uv_log: Path
) -> None:
    empty_tree = git(app, "hash-object", "-t", "tree", "-w", "--stdin")

    assert prepare(app, empty_tree, tmp_path / "into", 60) is None


def test_row_env_names_the_venv_and_forbids_a_sync(tmp_path: Path) -> None:
    assert row_env(tmp_path / "v") == {
        "UV_PROJECT_ENVIRONMENT": str(tmp_path / "v"),
        "UV_NO_SYNC": "1",
    }


def test_a_tree_row_gets_the_same_variables(estate: Path, app: Path, uv_log: Path) -> None:
    sha = git(app, "rev-parse", "HEAD")

    done = VerificationEngine(estate).verify_all(
        [row("A", tree=True), row("B", tree=True)], {"A": "app", "B": "app"}, ref=sha, jobs=2
    )

    venv = done[0].message.split()[0]
    assert [r.message for r in done] == [f"{venv} 1", f"{venv} 1"]
    assert len(sync_calls(uv_log)) == 1


def test_the_time_prepare_takes_counts_against_the_budget(
    estate: Path, app: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(repo_root: Path, sha: str, into: Path, timeout: int) -> Path:
        clock.advance(300)
        return into / "venv"

    monkeypatch.setattr(verification, "prepare", slow)
    sha = git(app, "rev-parse", "HEAD")

    done = VerificationEngine(estate, clock=clock).verify_all(
        [row("A"), row("B")], {"A": "app", "B": "app"}, ref=sha, jobs=2, budget=300
    )

    assert [(r.passed, r.timed_out, r.message) for r in done] == [
        (False, True, "not run: verification budget of 300 s spent")
    ] * 2


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_real_uv_rows_run_in_the_prepared_venv_and_leave_no_venv_in_their_extract(
    estate: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    project = estate / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        "[project]\nname = 'proj'\nversion = '0'\nrequires-python = '>=3.9'\n"
        "dependencies = []\n[tool.uv]\npackage = false\n"
    )
    git(project, "init", "-q", "-b", "main")
    for key, value in (("user.email", "tm@example.com"), ("user.name", "tm")):
        git(project, "config", key, value)
    git(project, "config", "commit.gpgsign", "false")
    lock = shutil.which("uv")
    assert lock is not None
    subprocess.run([lock, "lock", "--offline"], cwd=project, check=True, capture_output=True)
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "init")
    command = (
        f"d=$(mktemp -d) && trap 'rm -rf \"$d\"' EXIT && git -C {project} archive "
        '"$TM_VERIFY_REF" | tar -x -C "$d" && cd "$d" && uv run python -c pass && test ! -d .venv'
    )

    done = VerificationEngine(estate).verify_all(
        [row("A", command), row("B", command)],
        {"A": "proj", "B": "proj"},
        ref=git(project, "rev-parse", "HEAD"),
        jobs=2,
    )

    assert [r.passed for r in done] == [True, True]
