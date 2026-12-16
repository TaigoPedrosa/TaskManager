"""A sync an agent resolved on an approved container's branch is reviewed, that merge commit
alone, before the container merges; a clean sync merges with no re-review."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    git,
    junit_gate,
    make_estate,
    make_repo,
    on_branch,
    push_main,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import job_tok
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import Caps, Cycle, advance, claim, next_action, reset, resynced
from taskmanager.core.status import Action, Event, JobState, Merge, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.web.app import create_app
from taskmanager.web.events import Row, event_view

pytestmark = pytest.mark.usefixtures("unsynced")

S = Status
CAPS = Caps()
TRUE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)
APPROVED = Cycle(S.REVIEWED, container=True, outcome=Outcome.APPROVE, review_cycles=1)


def approved(tmp_path: Path, repos: tuple[str, ...] = ("api",)) -> Claims:
    """Plan P, whose task T is done, approved by its one review: its merge is its next step."""
    gates = {"main": TRUE, "parent": junit_gate(tmp_path)}
    config = ProjectConfig(repos={r: RepoConfig(push=True, gates=gates) for r in repos})
    claims = make_estate(tmp_path, repos, config=config)
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=S.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    for repo in repos:
        add(claims, f"T-{repo}", parent="P", repo=repo, merge=Merge.PARENT, status=S.DONE)
        on_branch(claims.root / repo, "tm/P", "app.py", "branch\n")
    return claims


def tm(claims: Claims, *args: str) -> dict[str, object]:
    got = CliRunner().invoke(app, [*args, "--json", "-C", str(claims.root)])
    assert got.exit_code in (0, 3), got.output
    doc = json.loads(got.output)
    assert isinstance(doc, dict)
    return doc


def resolve_conflicting_sync(claims: Claims, moved: str = "main\n") -> str:
    """The claim's sync of the moved target stops at a conflict in api, an agent resolves it on
    tm/P and resumes it; the merge commit it concluded."""
    api = claims.root / "api"
    push_main(api, "app.py", moved)
    landing = attach_landing(claims)
    held = claims.start("P", "merger", "s1")
    assert (held.action, held.reason) == (Action.BLOCKED, "syncing tm/P")
    assert held.job is not None
    assert landing.run(held.job) == JobState.NEEDS_AGENT
    handed = claims.start("P", "resolver", "s2")
    assert handed.action == Action.SYNC
    assert handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "app.py").write_text(f"both {moved}")
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-q", "--no-edit")
    merge = git(worktree, "rev-parse", "HEAD")
    assert landing.resume(held.job, token=job_tok(landing, held.job)) == JobState.SUCCEEDED
    assert git(api, "rev-parse", "tm/P") == merge
    return merge


def test_a_sync_an_agent_resolved_after_the_approve_sends_the_container_to_one_review_of_that_merge(
    tmp_path: Path,
) -> None:
    claims = approved(tmp_path)

    merge = resolve_conflicting_sync(claims)

    got = tm(claims, "task", "get", "P")
    assert (got["status"], got["next_action"], got["resync"]) == (
        "REVIEWED",
        "review",
        {"api": [merge]},
    )
    started = tm(claims, "task", "start", "P", "--agent", "reviewer", "--session", "s3")
    assert (started["action"], started["repos"], started["branch"]) == ("review", ["api"], "tm/P")
    assert started["ranges"] == {"api": [f"{merge}^!"]}
    assert stored(claims, "P").review_cycles == 1
    with TestClient(create_app(claims.root)) as client:
        assert client.get("/api/nodes/P").json()["node"]["resync"] == {"api": [merge]}
    (row,) = [
        Row("h", e)
        for e in claims.ops.ledger_repo.list_events(target_id="P")
        if e.command == "job sync"
    ]
    shown = event_view(row, {})
    assert shown["title"] == "Branch synced, its resolution owes a review"
    assert shown["body"] == [
        f"Own target: `origin/main` into `tm/P` in api, resolved by an agent in `{merge[:12]}`."
    ]

    token = str(started["token"])
    closed = CliRunner().invoke(
        app,
        ["task", "review", "P", "--agent", "reviewer", "--token", token, "--clean"]
        + ["-C", str(claims.root)],
    )
    assert closed.exit_code == 0, closed.output

    after = tm(claims, "task", "get", "P")
    assert (after["status"], after["next_action"], after["resync"]) == ("REVIEWED", "merge", {})
    assert stored(claims, "P").review_cycles == 1


def test_each_sync_resolved_before_the_review_is_read_by_it(tmp_path: Path) -> None:
    claims = approved(tmp_path)
    first = resolve_conflicting_sync(claims)

    second = resolve_conflicting_sync(claims, "main again\n")

    started = tm(claims, "task", "start", "P", "--agent", "reviewer", "--session", "s3")
    assert started["ranges"] == {"api": [f"{first}^!", f"{second}^!"]}


def test_only_the_repository_whose_sync_was_resolved_is_reviewed(tmp_path: Path) -> None:
    claims = approved(tmp_path, ("api", "web"))
    push_main(claims.root / "web", "z.py", "moved\n")

    merge = resolve_conflicting_sync(claims)

    git(claims.root / "web", "merge-base", "--is-ancestor", "origin/main", "tm/P")
    got = tm(claims, "task", "get", "P")
    assert (got["next_action"], got["resync"]) == ("review", {"api": [merge]})
    started = tm(claims, "task", "start", "P", "--agent", "reviewer", "--session", "s3")
    assert (started["repos"], started["ranges"]) == (["api"], {"api": [f"{merge}^!"]})


def test_the_lease_doc_carries_the_claims_ranges(tmp_path: Path) -> None:
    claims = approved(tmp_path, ("api", "web"))
    merge = resolve_conflicting_sync(claims)
    started = tm(claims, "task", "start", "P", "--agent", "reviewer", "--session", "s3")

    lease = tm(claims, "task", "get", "P", "--fields", "lease")["lease"]

    assert isinstance(lease, dict)
    assert (lease["repos"], lease["ranges"]) == (started["repos"], started["ranges"])
    assert (lease["repos"], lease["ranges"]) == (["api"], {"api": [f"{merge}^!"]})
    assert lease["bases"] == started["bases"]


def test_an_import_stating_an_owed_resolution_is_refused(tmp_path: Path) -> None:
    claims = approved(tmp_path)
    doc = tmp_path / "doc.yaml"
    doc.write_text("spec:\n  id: S9\n  title: t\n  resync: {api: [abc]}\n", encoding="utf-8")

    got = CliRunner().invoke(app, ["import", "-f", str(doc), "-C", str(claims.root)])

    assert got.exit_code == 1
    assert "keys a step writes (spec: resync)" in got.output


def test_a_clean_sync_after_the_approve_leaves_the_container_at_its_merge(tmp_path: Path) -> None:
    claims = approved(tmp_path)
    push_main(claims.root / "api", "z.py", "moved\n")
    landing = attach_landing(claims)
    held = claims.start("P", "merger", "s1")
    assert held.job is not None

    assert landing.run(held.job) == JobState.SUCCEEDED

    got = tm(claims, "task", "get", "P")
    assert (got["status"], got["next_action"], got["resync"]) == ("REVIEWED", "merge", {})
    assert claims.start("P", "merger", "s1").action == Action.MERGE


def test_a_resolved_sync_before_any_approve_owes_no_review_of_its_own(tmp_path: Path) -> None:
    claims = approved(tmp_path)
    with claims.nodes.transaction():
        claims.nodes.save_node(
            stored(claims, "P").model_copy(
                update={"status": S.IMPLEMENTED, "outcome": None, "review_cycles": 0}
            )
        )

    resolve_conflicting_sync(claims)

    got = tm(claims, "task", "get", "P")
    assert (got["status"], got["next_action"], got["resync"]) == ("IMPLEMENTED", "review", {})
    started = tm(claims, "task", "start", "P", "--agent", "reviewer", "--session", "s3")
    assert started["action"] == "review"
    assert "ranges" not in started


def test_the_resolved_merge_survives_an_export_and_its_restore(tmp_path: Path) -> None:
    claims = approved(tmp_path)
    merge = resolve_conflicting_sync(claims)
    exported = tmp_path / "export"
    runner = CliRunner()
    assert runner.invoke(app, ["export", str(exported), "-C", str(claims.root)]).exit_code == 0

    dest = tmp_path / "copy" / "estate"
    dest.mkdir(parents=True)
    make_repo(dest, "api")
    restored = runner.invoke(app, ["restore", str(exported), "-C", str(dest)])

    assert restored.exit_code == 0, restored.output
    got = json.loads(runner.invoke(app, ["task", "get", "P", "--json", "-C", str(dest)]).output)
    assert (got["next_action"], got["resync"]) == ("review", {"api": [merge]})


def test_a_resolution_on_a_branch_other_than_the_nodes_own_is_recorded_on_none(
    tmp_path: Path,
) -> None:
    """X builds on tm/P and depends on Y, whose landing on main conflicts with tm/P: its claim
    syncs main into tm/P, which is P's branch, not X's."""
    claims = make_estate(tmp_path)
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=S.DONE)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    on_branch(api, "tm/P", "app.py", "parent\n")
    push_main(api, "app.py", "main\n")
    branch_at(api, "tm/Y")
    landing = attach_landing(claims)
    held = claims.start("X", "implementer", "s1")
    assert held.job is not None
    assert landing.run(held.job) == JobState.NEEDS_AGENT
    handed = claims.start("X", "resolver", "s2")
    assert (handed.action, handed.branch) == (Action.SYNC, "tm/P")
    assert handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "app.py").write_text("both\n")
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-q", "--no-edit")

    assert landing.resume(held.job, token=job_tok(landing, held.job)) == JobState.SUCCEEDED

    job = claims.jobs.get(held.job)
    assert job is not None and "resolved" not in job.result
    (event,) = [
        e for e in claims.ops.ledger_repo.list_events(target_id="X") if e.command == "job sync"
    ]
    assert [sorted(u) for u in event.payload["units"]] == [["branch", "kind", "repo", "source"]]


@pytest.mark.parametrize(
    "before",
    [
        APPROVED,
        Cycle(S.FIXED, True, outcome=Outcome.APPROVE, fix_for=Outcome.APPROVE, review_cycles=1),
    ],
)
def test_a_resolved_sync_after_an_approve_is_one_uncounted_review_whose_approve_merges(
    before: Cycle,
) -> None:
    owed = resynced(before)
    assert next_action(owed) == Action.REVIEW

    reviewing = claim(owed)
    assert (reviewing.status, reviewing.review_cycles) == (S.REVIEWING, before.review_cycles)
    approved = advance(reviewing, Event.APPROVE, CAPS)
    assert (approved.resync, next_action(approved)) == (False, Action.MERGE)
    given_back = advance(reviewing, Event.RELEASE, CAPS)
    assert (given_back.status, given_back.resync) == (before.status, True)
    assert next_action(given_back) == Action.REVIEW


@pytest.mark.parametrize(
    "before",
    [
        APPROVED,
        Cycle(S.FIXED, True, outcome=Outcome.APPROVE, fix_for=Outcome.APPROVE, review_cycles=1),
    ],
)
def test_a_rejected_resolution_goes_to_its_fix(before: Cycle) -> None:
    rejected = advance(claim(resynced(before)), Event.REJECT, CAPS)

    assert (rejected.status, rejected.outcome, rejected.resync) == (
        S.REVIEWED,
        Outcome.REJECT,
        False,
    )
    assert next_action(rejected) == Action.FIX


@pytest.mark.parametrize(
    "before",
    [
        replace(APPROVED, container=False),
        Cycle(S.IMPLEMENTED, container=True),
        Cycle(S.FIXED, container=True, outcome=Outcome.REJECT, fix_for=Outcome.REJECT),
    ],
)
def test_a_resolved_sync_without_an_approve_on_a_container_owes_nothing(before: Cycle) -> None:
    assert resynced(before) == before


def test_a_reset_drops_an_owed_resolution_review() -> None:
    cleared = reset(resynced(APPROVED), S.DONE, None)

    assert cleared.resync is False
