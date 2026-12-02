import json
import subprocess
import threading
from pathlib import Path

import pytest
from lifecycle_estate import add, make_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.status import Action
from taskmanager.engine import claims as claims_module
from taskmanager.engine.claims import Claims
from taskmanager.engine.git import GitManager


def estate(tmp_path: Path) -> tuple[Claims, Path]:
    claims = make_estate(tmp_path)
    add(claims, "T1", files=["src/a.py"])
    return claims, tmp_path / "wt"


def start_cli(claims: Claims, wt: Path) -> dict[str, str]:
    got = CliRunner().invoke(
        cli_app,
        [
            *("task", "start", "T1", "--agent", "a1", "--session", "s1", "--json"),
            *("--worktree-dir", str(wt), "-C", str(claims.root)),
        ],
    )
    assert got.exit_code == 0, got.output
    return json.loads(got.output)  # type: ignore[no-any-return]


def test_a_directory_git_does_not_register_never_refuses_the_next_claim(tmp_path: Path) -> None:
    claims, wt = estate(tmp_path)
    half = wt / "api-T1"
    (half / "src").mkdir(parents=True)
    (half / "src" / "partial.py").write_text("x")

    claimed = start_cli(claims, wt)

    assert claimed["action"] == "implement"
    assert not (half / "src" / "partial.py").exists()
    assert (half / "README.md").exists()


def test_a_registration_whose_directory_is_gone_never_refuses_the_next_claim(
    tmp_path: Path,
) -> None:
    claims, wt = estate(tmp_path)
    repo = claims.root / "api"
    stale = tmp_path / "elsewhere"
    subprocess.run(
        ["git", "worktree", "add", "-q", "--no-track", "-b", "tm/T1", str(stale), "HEAD"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["rm", "-rf", str(stale)], check=True)

    claimed = start_cli(claims, wt)

    assert claimed["action"] == "implement"
    assert (wt / "api-T1" / "README.md").exists()


def test_a_registered_worktree_with_uncommitted_work_is_never_removed(tmp_path: Path) -> None:
    claims, wt = estate(tmp_path)
    repo = claims.root / "api"
    kept = wt / "api-T1"
    GitManager(repo).create_worktree("tm/T1", kept, "HEAD")
    (kept / "work.py").write_text("unsaved")

    claimed = start_cli(claims, wt)

    assert claimed["action"] == "implement"
    assert (kept / "work.py").read_text() == "unsaved"


@pytest.mark.parametrize("successor", [False, True])
def test_a_start_that_finishes_after_its_claim_was_released_leaves_no_lease_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, successor: bool
) -> None:
    claims, wt = estate(tmp_path)
    checked_out, proceed = threading.Event(), threading.Event()
    real = GitManager.create_worktree

    def slow(self: GitManager, branch: str, path: Path, base: str = "HEAD") -> Path:
        made = real(self, branch, path, base)
        checked_out.set()
        assert proceed.wait(10), "the test never let the checkout finish"
        return made

    monkeypatch.setattr(claims_module.GitManager, "create_worktree", slow)
    result: list[object] = []
    late = threading.Thread(
        target=lambda: result.append(claims.start("T1", "a1", "s1", worktree_dir=wt))
    )
    late.start()
    assert checked_out.wait(10), "the start never reached its checkout"
    claims.release("T1")
    if successor:
        monkeypatch.setattr(claims_module.GitManager, "create_worktree", real)
        assert claims.start("T1", "a2", "s2", worktree_dir=wt).action == Action.IMPLEMENT
    proceed.set()
    late.join(10)
    assert not late.is_alive()

    (started,) = result
    assert started.action == Action.BLOCKED  # type: ignore[attr-defined]
    lease = claims.runtime.get_lease("T1")
    assert (lease.agent_id if lease else None) == ("a2" if successor else None)


def test_a_late_implement_start_leaves_a_branch_that_already_holds_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, wt = estate(tmp_path)
    repo = claims.root / "api"
    checked_out, proceed = threading.Event(), threading.Event()
    real = GitManager.create_worktree

    def slow(self: GitManager, branch: str, path: Path, base: str = "HEAD") -> Path:
        made = real(self, branch, path, base)
        (made / "work.py").write_text("committed")
        for cmd in (["add", "work.py"], ["commit", "-q", "-m", "work"]):
            subprocess.run(["git", *cmd], cwd=made, check=True)
        checked_out.set()
        assert proceed.wait(10), "the test never let the checkout finish"
        return made

    monkeypatch.setattr(claims_module.GitManager, "create_worktree", slow)
    result: list[object] = []
    late = threading.Thread(
        target=lambda: result.append(claims.start("T1", "a1", "s1", worktree_dir=wt))
    )
    late.start()
    assert checked_out.wait(10), "the start never reached its checkout"
    claims.release("T1")
    proceed.set()
    late.join(10)
    assert not late.is_alive()

    (started,) = result
    assert started.action == Action.BLOCKED  # type: ignore[attr-defined]
    shown = subprocess.run(
        ["git", "show", "tm/T1:work.py"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert shown.stdout == "committed"
