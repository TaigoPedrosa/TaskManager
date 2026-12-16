"""A reviewed plan driven end to end on a scratch estate with real landings: its one review reads
its branch before its one merge; the fix of what that review found merges without a second; a
sensitive fix takes one review, and a rejection there fails it to its owner; and work that
depends on the plan starts as soon as it merges."""

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import (
    Action,
    DecisionStatus,
    FindingState,
    JobState,
    Severity,
    Status,
)
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims.result import ClaimResult
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs
from taskmanager.renderers.importers import BulkImporter

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import (
    Templates,
    attach_landing,
    commit,
    declare,
    git,
    make_estate,
    planned_now,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import proved, tok
from support.proofs import prove_tasks

MAIN_GATE = ProjectConfig(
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

MIGRATION = "api/migrations/versions/0001_tenants.py"
DOCUMENT: dict[str, Any] = {
    "spec": {"id": "S", "title": "Spec", "review": False, "fix": False},
    "plans": [
        {
            "id": "S-P",
            "title": "Plan",
            "review": True,
            "fix": True,
            "merge": "spec",
            "tasks": [
                {"id": "S-P-A", "title": "A", "target_repo": "api", "merge": "parent"},
                {"id": "S-P-B", "title": "B", "target_repo": "api", "merge": "parent"},
            ],
        }
    ],
    "tasks": [
        {"id": "S-NEXT", "title": "Next", "target_repo": "api", "depends_on": ["S-P"]},
        {
            "id": "S-MIG",
            "title": "Migration",
            "target_repo": "api",
            "frontmatter": {"declared_files": [MIGRATION]},
        },
    ],
}

Estate = tuple[Claims, MergeJobs]


pytestmark = pytest.mark.usefixtures("unsynced")


def build_fresh(root: Path) -> Claims:
    claims = make_estate(root, config=MAIN_GATE)
    BulkImporter(claims.nodes, claims.ops).import_dict(copy.deepcopy(DOCUMENT))
    prove_tasks(claims.nodes)
    return claims


def build_reviewable(root: Path) -> Claims:
    claims = build_fresh(root)
    children_landed((claims, attach_landing(claims)))
    return claims


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> Templates:
    return Templates(tmp_path_factory.mktemp("templates"))


@pytest.fixture
def fresh(templates: Templates, tmp_path: Path) -> Estate:
    claims = templates.copy("fresh", build_fresh, tmp_path / "copy")
    return claims, attach_landing(claims)


@pytest.fixture
def estate(templates: Templates, tmp_path: Path) -> Estate:
    """Both tasks landed on `tm/S-P`, the plan's review next."""
    claims = templates.copy("reviewable", build_reviewable, tmp_path / "copy")
    return claims, attach_landing(claims)


def implement(claims: Claims, node_id: str, path: str, content: str) -> None:
    result = claims.start(node_id, "implementer", "s1")
    assert result.action == Action.IMPLEMENT, result
    assert result.worktree is not None
    commit(Path(result.worktree), path, content, f"{node_id}: {path}")
    declare(claims, node_id, path)
    proved(claims, node_id)
    assert claims.complete(node_id, token=tok(claims, node_id)) == Status.IMPLEMENTED


def land(estate: Estate, node_id: str) -> Status:
    claims, landing = estate
    result = claims.start(node_id, "lander", "s1")
    assert result.action == Action.MERGE, result
    assert result.job is not None
    assert landing.run(result.job) == JobState.SUCCEEDED
    return Status(stored(claims, node_id).status)


def review(claims: Claims, node_id: str, *blocking: str) -> tuple[ClaimResult, Status]:
    """Claims `node_id`'s review and records each of `blocking`: rejected over them, or approved
    clean when there are none."""
    result = claims.start(node_id, "reviewer", "s1")
    assert result.action == Action.REVIEW, result
    for breaks in blocking:
        claims.add_finding(node_id, Severity.BLOCKING, "a.py", breaks, token=tok(claims, node_id))
    return result, claims.review(
        node_id, approve=not blocking, clean=not blocking, token=tok(claims, node_id)
    )


def children_landed(estate: Estate) -> None:
    """Both tasks implemented and landed on tm/S-P with no review of their own."""
    claims, _landing = estate
    for task, path in (("S-P-A", "a.py"), ("S-P-B", "b.py")):
        assert (stored(claims, task).review, stored(claims, task).fix) == (False, False)
        implement(claims, task, path, f"{task}\n")
        assert land(estate, task) == Status.DONE
    assert stored(claims, "S-P").status == Status.IMPLEMENTED


def next_step(claims: Claims, node_id: str) -> tuple[Action | None, str | None]:
    return claims.next_step(stored(claims, node_id), claims.snapshots.build())


def test_a_reviewed_plan_is_reviewed_on_its_branch_and_its_one_merge_completes_it(
    estate: Estate,
) -> None:
    claims, _landing = estate
    api = claims.root / "api"
    assert next_step(claims, "S-P")[0] == Action.REVIEW

    claim, status = review(claims, "S-P")

    assert (claim.branch, claim.base, claim.repos) == ("tm/S-P", "main", ["api"])
    assert status == Status.REVIEWED
    assert "a.py" not in git(api, "ls-tree", "--name-only", "origin/main").splitlines()
    assert land(estate, "S-P") == Status.DONE
    assert git(api, "show", "origin/main:a.py") == "S-P-A"
    assert stored(claims, "S-P").review_cycles == 1


def test_a_rejected_plan_is_fixed_on_its_branch_and_completes_on_its_merge_with_no_second_review(
    estate: Estate,
) -> None:
    claims, _landing = estate
    api = claims.root / "api"
    assert review(claims, "S-P", "wrong greeting")[1] == Status.REVIEWED

    fix = claims.start("S-P", "fixer", "s1")
    assert fix.action == Action.FIX
    worktree = Path(fix.worktrees["api"])
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "tm/S-P"
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/S-P")
    fixed = commit(worktree, "a.py", "fixed\n", "S-P: fix a.py")
    claims.answer_finding("S-P", 1, FindingState.CLOSED, fixed, token=tok(claims, "S-P"))
    proved(claims, "S-P")
    assert claims.complete("S-P", token=tok(claims, "S-P")) == Status.FIXED

    assert land(estate, "S-P") == Status.DONE
    assert git(api, "show", "origin/main:a.py") == "fixed"
    assert next_step(claims, "S-P") == (None, None)
    assert stored(claims, "S-P").review_cycles == 1


def sensitive_fix(claims: Claims) -> None:
    """S-MIG writes a migration: reviewed, rejected, and fixed once."""
    implement(claims, "S-MIG", MIGRATION, "create table tenants();\n")
    assert review(claims, "S-MIG", "the tenants table has no key")[1] == Status.REVIEWED
    fix = claims.start("S-MIG", "fixer", "s1")
    assert fix.action == Action.FIX and fix.worktree is not None
    fixed = commit(Path(fix.worktree), MIGRATION, "create table tenants(id int);\n", "S-MIG: fix")
    claims.answer_finding("S-MIG", 1, FindingState.CLOSED, fixed, token=tok(claims, "S-MIG"))
    proved(claims, "S-MIG")
    assert claims.complete("S-MIG", token=tok(claims, "S-MIG")) == Status.FIXED


def test_a_sensitive_fix_takes_one_review_and_its_rejection_fails_it_to_a_decision(
    fresh: Estate,
) -> None:
    claims, _landing = fresh
    sensitive_fix(claims)

    claim = claims.start("S-MIG", "reviewer", "s1")
    claims.reopen_finding("S-MIG", 1, token=tok(claims, "S-MIG"))
    status = claims.review("S-MIG", approve=False, token=tok(claims, "S-MIG"))

    assert claim.branch == "tm/S-MIG"
    assert status == Status.FAILED
    assert claims.start("S-MIG", "investigator", "s1").action == Action.INVESTIGATE
    claims.ops.set_section("S-MIG", "notes", "the rejection asks for a key column")
    proved(claims, "S-MIG")
    assert claims.complete("S-MIG", token=tok(claims, "S-MIG")) == Status.REVIEWED
    fix = claims.start("S-MIG", "fixer", "s1")
    fixed = commit(
        Path(fix.worktree or ""),
        MIGRATION,
        "create table tenants(id int, a int);\n",
        "S-MIG: fix 2",
    )
    claims.answer_finding("S-MIG", 1, FindingState.CLOSED, fixed, token=tok(claims, "S-MIG"))
    proved(claims, "S-MIG")
    assert claims.complete("S-MIG", token=tok(claims, "S-MIG")) == Status.FIXED
    claims.start("S-MIG", "reviewer", "s1")
    claims.reopen_finding("S-MIG", 1, token=tok(claims, "S-MIG"))
    assert claims.review("S-MIG", approve=False, token=tok(claims, "S-MIG")) == Status.FAILED
    decisions = [
        dep
        for dep in claims.nodes.get_dependencies("S-MIG")
        if stored(claims, dep).kind == NodeKind.DECISION
    ]
    assert [stored(claims, d).status for d in decisions] == [DecisionStatus.OPEN]


def test_work_depending_on_a_plan_waits_until_the_plan_lands(fresh: Estate) -> None:
    claims, _landing = fresh
    blocked = claims.start("S-NEXT", "implementer", "s1")
    assert (blocked.action, blocked.reason) == (Action.BLOCKED, "waits on S-P")


def test_work_depending_on_a_plan_waits_through_its_review_and_starts_once_it_merges(
    estate: Estate,
) -> None:
    claims, _landing = estate
    blocked = claims.start("S-NEXT", "implementer", "s1")
    assert (blocked.action, blocked.reason) == (Action.BLOCKED, "waits on S-P")
    assert review(claims, "S-P")[1] == Status.REVIEWED
    assert land(estate, "S-P") == Status.DONE

    started = claims.start("S-NEXT", "implementer", "s1")

    assert started.action == Action.IMPLEMENT
    assert started.worktree is not None
    assert (Path(started.worktree) / "a.py").read_text() == "S-P-A\n"


def test_wave_discover_and_the_waves_view_agree_on_a_plan_s_review_and_a_sensitive_fix(
    estate: Estate,
) -> None:
    claims, _landing = estate
    sensitive_fix(claims)
    root = claims.root

    res = CliRunner().invoke(
        cli_app,
        [
            "wave",
            "discover",
            "--session",
            "w",
            "-C",
            str(root),
        ],
    )
    assert res.exit_code == 0, res.output
    chosen = [(c["id"], c["action"]) for c in json.loads(res.stdout.splitlines()[0])["chosen"]]

    assert sorted(chosen) == [("S-MIG", "review"), ("S-P", "review")]
    assert planned_now(root) == sorted(chosen)
