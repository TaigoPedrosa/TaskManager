"""A claim's keys are located in the tree it is cut from, in the tip of each of its task's branches,
live or retired, and in the commit each of those was cut from. So a name the task's own implement
added locates before the task lands, and one it removed locates on every fix claim: before the task
lands, after it lands, after a post-landing fix continued its branch, and after a fix recut it from
the base."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from taskmanager.core.enums import LockType, NodeKind
from taskmanager.core.lockscope import LockKey, LockKeyError, parse_key
from taskmanager.core.status import Action
from taskmanager.engine import git as gitops
from taskmanager.engine import selection
from taskmanager.engine.claims.start import ClaimsStart

REMOVED = "a.py::old_helper"
NEVER_HELD = "a.py::Gone.method"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def commit(repo: Path, name: str, text: str, message: str) -> None:
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "plan")
    commit(tmp_path, "a.py", "def old_helper():\n    return 1\n", "base")
    return tmp_path


def implement_removing_the_helper(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "tm/T")
    commit(repo, "a.py", "def other():\n    return 2\n", "implement")
    git(repo, "checkout", "-q", "plan")


def land(repo: Path) -> None:
    git(repo, "merge", "-q", "--no-ff", "-m", "land", "tm/T")
    commit(repo, "b.py", "x = 1\n", "later on the target")


def continue_and_fix(repo: Path) -> None:
    git(repo, "checkout", "-q", "tm/T")
    git(repo, "merge", "-q", "--no-ff", "-m", "continue", "plan")
    commit(repo, "a.py", "def other():\n    return 3\n", "fix")
    git(repo, "checkout", "-q", "plan")


def claims_over(repo: Path, monkeypatch: pytest.MonkeyPatch, *keys: str) -> Any:
    claims = object.__new__(ClaimsStart)
    claims.root = repo.parent
    held = [LockKey(parse_key(key), LockType.EXCLUSIVE) for key in keys]
    claims.nodes = SimpleNamespace(declared_keys=lambda node_id, strict: held)
    monkeypatch.setattr(ClaimsStart, "branch_of", lambda self, node_id: f"tm/{node_id}")
    monkeypatch.setattr(ClaimsStart, "repos_of", lambda self, node_id: [repo.name])
    monkeypatch.setattr(ClaimsStart, "_base_text_ref", lambda self, node_id, name: "plan")
    return claims


TASK = SimpleNamespace(id="T", kind=NodeKind.TASK)


def test_the_fork_point_is_the_commit_the_branch_was_cut_from_after_landings_and_continues(
    repo: Path,
) -> None:
    cut = git(repo, "rev-parse", "plan")
    implement_removing_the_helper(repo)
    land(repo)
    continue_and_fix(repo)

    assert gitops.fork_point(repo, git(repo, "rev-parse", "tm/T"), "plan") == cut


def test_a_branch_sharing_no_first_parent_commit_with_the_base_has_no_fork_point(
    repo: Path,
) -> None:
    git(repo, "checkout", "-q", "--orphan", "other")
    commit(repo, "c.py", "y = 1\n", "unrelated")

    assert gitops.fork_point(repo, git(repo, "rev-parse", "other"), "plan") == ""


def test_a_fix_of_a_task_not_yet_landed_locates_the_name_its_implement_removed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(repo, "checkout", "-q", "-b", "tm/T")
    commit(repo, "a.py", "def other():\n    return 2\n", "implement")
    git(repo, "checkout", "-q", "plan")
    commit(repo, "a.py", "def renamed():\n    return 1\n", "the base moves on")

    assert claims_over(repo, monkeypatch, REMOVED)._unlocated_reason(TASK, Action.FIX) is None


def test_a_fix_after_the_task_landed_locates_the_name_its_implement_removed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    implement_removing_the_helper(repo)
    land(repo)

    assert claims_over(repo, monkeypatch, REMOVED)._unlocated_reason(TASK, Action.FIX) is None


def test_a_fix_after_a_post_landing_fix_continued_the_branch_locates_that_name(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    implement_removing_the_helper(repo)
    land(repo)
    continue_and_fix(repo)

    assert claims_over(repo, monkeypatch, REMOVED)._unlocated_reason(TASK, Action.FIX) is None


def test_a_second_fix_after_a_recut_locates_the_name_its_implement_removed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    implement_removing_the_helper(repo)
    land(repo)
    git(repo, "branch", "-m", "tm/T", "tm/T@1")
    git(repo, "checkout", "-q", "-b", "tm/T", "plan")
    commit(repo, "a.py", "def other():\n    return 3\n", "fix")
    git(repo, "checkout", "-q", "plan")

    assert claims_over(repo, monkeypatch, REMOVED)._unlocated_reason(TASK, Action.FIX) is None


ADDED = ("a.py::Config.load", "a.py::helper", "a.py::Config.retries_max")


@pytest.mark.parametrize("action", [Action.FIX, Action.IMPLEMENT])
def test_a_fix_before_landing_locates_a_key_its_implement_added_as_does_the_implement_claimed_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch, action: Action
) -> None:
    commit(repo, "a.py", "class Config:\n    def load(self):\n        return 1\n", "config")
    git(repo, "checkout", "-q", "-b", "tm/T")
    commit(
        repo,
        "a.py",
        "class Config:\n    retries_max = 3\n\n    def load(self):\n        return 1\n\n\n"
        "def helper():\n    return 2\n",
        "implement",
    )
    git(repo, "checkout", "-q", "plan")

    assert claims_over(repo, monkeypatch, *ADDED)._unlocated_reason(TASK, action) is None


def test_a_key_the_tasks_history_never_held_refuses_naming_its_nearest_ancestor(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    implement_removing_the_helper(repo)
    land(repo)
    continue_and_fix(repo)

    reason = claims_over(repo, monkeypatch, NEVER_HELD)._unlocated_reason(TASK, Action.FIX)

    assert reason is not None
    assert NEVER_HELD in reason and "nearest existing ancestor is a.py" in reason


@pytest.mark.parametrize("action", [Action.IMPLEMENT, Action.FIX])
def test_a_claim_with_no_branch_locates_at_its_base_alone(
    repo: Path, monkeypatch: pytest.MonkeyPatch, action: Action
) -> None:
    commit(repo, "a.py", "def other():\n    return 2\n", "the base moves on")

    reason = claims_over(repo, monkeypatch, REMOVED)._unlocated_reason(TASK, action)

    assert reason is not None and REMOVED in reason


def test_whole_file_keys_containers_and_other_steps_locate_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = claims_over(repo, monkeypatch, REMOVED)
    plan = SimpleNamespace(id="P", kind=NodeKind.PLAN)

    assert claims._unlocated_reason(TASK, Action.REVIEW) is None
    assert claims._unlocated_reason(plan, Action.FIX) is None
    assert claims_over(repo, monkeypatch, "z.py")._unlocated_reason(TASK, Action.FIX) is None


def test_a_key_the_grammar_refuses_is_the_reason(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = claims_over(repo, monkeypatch)

    def refused(node_id: str, strict: bool) -> list[LockKey]:
        raise LockKeyError("./a.py is no key")

    claims.nodes = SimpleNamespace(declared_keys=refused)

    assert claims._unlocated_reason(TASK, Action.FIX) == "T: ./a.py is no key"


def blocked_over(repo: Path, monkeypatch: pytest.MonkeyPatch, *keys: str) -> Any:
    claims = claims_over(repo, monkeypatch, *keys)
    claims.config = SimpleNamespace(repo_order=())
    monkeypatch.setattr(selection, "blocked_reason_before_condition", lambda *a: None)
    monkeypatch.setattr(selection, "blocked_reason_after_condition", lambda *a, **k: None)
    monkeypatch.setattr(ClaimsStart, "_condition_reason", lambda self, *a: None)
    return claims


def test_discovery_holds_a_fix_whose_key_names_nothing_with_the_claims_refusal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    implement_removing_the_helper(repo)
    land(repo)
    continue_and_fix(repo)

    reason = blocked_over(repo, monkeypatch, NEVER_HELD).blocked_reason(TASK, None, Action.FIX)

    assert reason is not None and NEVER_HELD in reason


def test_discovery_offers_a_fix_once_its_key_locates(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    implement_removing_the_helper(repo)
    land(repo)
    continue_and_fix(repo)

    assert blocked_over(repo, monkeypatch, REMOVED).blocked_reason(TASK, None, Action.FIX) is None
