"""A completed spec reopened through `tm task reopen` and landed again by the real `MergeJobs`, on
git repositories with a bare remote: the target gains one more commit, `tm/<id>` stays a
fast-forward of every tip already pushed, and a reopen on a new branch names the set-aside branch
as the spec's backup once it has landed again."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.status import Action, JobState, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs

# The estate helpers sit beside the unit tests, with no __init__.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import (
    Templates,
    attach_landing,
    commit,
    declare,
    git,
    make_estate,
    push_main,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import proved, tok
from support.proofs import prove_tasks

CONFIG = ProjectConfig(
    repos={
        "api": RepoConfig(
            push=True,
            gates={
                "main": Gate(
                    failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60
                )
            },
        )
    }
)

UNREVIEWED: dict[str, Any] = {"review": False, "fix": False}

pytestmark = pytest.mark.usefixtures("unsynced")


def tm(root: Path, *args: str, stdin: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(cli_app, [*args, "-C", str(root)], input=stdin)
    return result.exit_code, " ".join(result.output.split())


def document(plan: str, task: str, *, under_stored_spec: bool = False) -> dict[str, Any]:
    return {
        "spec": {"id": "S"} if under_stored_spec else {"id": "S", "title": "Spec", **UNREVIEWED},
        "plans": [
            {
                "id": plan,
                "title": plan,
                **UNREVIEWED,
                "tasks": [
                    {
                        "id": task,
                        "title": task,
                        "target_repo": "api",
                        "merge": "parent",
                        **UNREVIEWED,
                    }
                ],
            }
        ],
    }


def land(claims: Claims, landing: MergeJobs, node_id: str) -> None:
    result = claims.start(node_id, "merger", "s1")
    assert result.action == Action.MERGE, result.reason
    assert result.job is not None
    assert landing.run(result.job) == JobState.SUCCEEDED
    assert stored(claims, node_id).status == Status.DONE


def build(claims: Claims, landing: MergeJobs, plan: str, task: str, path: str) -> Path:
    """Claims `task`, commits `path` in its worktree, and lands it and then `plan`."""
    built = claims.start(task, "agent", "s1")
    assert built.action == Action.IMPLEMENT, built.reason
    assert built.worktree is not None
    worktree = Path(built.worktree)
    commit(worktree, path, f"{path}\n", f"{task}: {path}")
    declare(claims, task, path)
    proved(claims, task)
    assert claims.complete(task, token=tok(claims, task)) == Status.IMPLEMENTED
    land(claims, landing, task)
    land(claims, landing, plan)
    return worktree


def build_landed_spec(root: Path) -> Claims:
    claims = make_estate(root, config=CONFIG)
    code, output = tm(claims.root, "import", stdin=json.dumps(document("S-P1", "S-P1-T")))
    assert code == 0, output
    prove_tasks(claims.nodes)
    landing = attach_landing(claims)
    build(claims, landing, "S-P1", "S-P1-T", "one.py")
    land(claims, landing, "S")
    return claims


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> Templates:
    return Templates(tmp_path_factory.mktemp("templates"))


def landed_spec(templates: Templates, tmp_path: Path) -> tuple[Claims, MergeJobs, Path, Path]:
    """S, completed with one plan landed under it, and its branch pushed to a bare remote."""
    claims = templates.copy("landed", build_landed_spec, tmp_path / "copy")
    api = claims.root / "api"
    remote = tmp_path / "pushed.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(api, "push", "-q", str(remote), "tm/S")
    return claims, attach_landing(claims), api, remote


def reopen_and_reland(claims: Claims, landing: MergeJobs, *flags: str) -> Path:
    """Reopens S, imports a second plan under it and lands that plan and S again; returns the
    worktree the new task was claimed in."""
    code, output = tm(claims.root, "task", "reopen", "S", "--note", "more", *flags)
    assert code == 0, output
    assert stored(claims, "S").status == Status.READY
    code, output = tm(
        claims.root, "import", stdin=json.dumps(document("S-P2", "S-P2-T", under_stored_spec=True))
    )
    assert code == 0, output
    prove_tasks(claims.nodes)
    worktree = build(claims, landing, "S-P2", "S-P2-T", "two.py")
    land(claims, landing, "S")
    return worktree


def test_a_reopened_spec_lands_its_new_child_as_one_more_commit_and_the_branch_pushes_fast_forward(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api, remote = landed_spec(templates, tmp_path)
    pushed = git(remote, "rev-parse", "tm/S")
    moved = push_main(api, "other.py", "other\n")

    code, output = tm(claims.root, "task", "reopen", "S", "--note", "more")

    assert code == 0, output
    assert stored(claims, "S").status == Status.READY
    assert not git(api, "branch", "--list", "tm/S@*")
    code, output = tm(
        claims.root, "import", stdin=json.dumps(document("S-P2", "S-P2-T", under_stored_spec=True))
    )
    assert code == 0, output
    prove_tasks(claims.nodes)
    built = claims.start("S-P2-T", "agent", "s1")
    assert built.action == Action.IMPLEMENT and built.worktree is not None
    assert git(Path(built.worktree), "merge-base", "--is-ancestor", moved, "HEAD") == ""
    commit(Path(built.worktree), "two.py", "two\n", "S-P2-T: two.py")
    declare(claims, "S-P2-T", "two.py")
    proved(claims, "S-P2-T")
    assert claims.complete("S-P2-T", token=tok(claims, "S-P2-T")) == Status.IMPLEMENTED
    land(claims, landing, "S-P2-T")
    land(claims, landing, "S-P2")

    land(claims, landing, "S")

    assert git(api, "rev-list", "--count", f"{moved}..origin/main") == "1"
    assert git(api, "rev-list", "--parents", "-n1", "origin/main").split()[1:] == [moved]
    assert git(api, "show", "origin/main:two.py") == "two"
    assert git(api, "show", "origin/main:one.py") == "one.py"
    git(api, "merge-base", "--is-ancestor", pushed, "tm/S")
    git(api, "push", str(remote), "tm/S")
    assert git(remote, "rev-parse", "tm/S") == git(api, "rev-parse", "tm/S")


def test_a_spec_reopened_on_a_new_branch_names_its_set_aside_branch_as_backup_once_it_lands_again(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api, _ = landed_spec(templates, tmp_path)
    code, output = tm(claims.root, "task", "get", "S", "--json")
    assert code == 0 and json.loads(output)["backup"] == "tm/S", output
    old = git(api, "rev-parse", "tm/S")

    reopen_and_reland(claims, landing, "--new-branch")

    assert git(api, "rev-parse", "tm/S@1") == old
    code, output = tm(claims.root, "task", "get", "S", "--json")
    assert code == 0, output
    assert json.loads(output)["backup"] == "tm/S@1"
