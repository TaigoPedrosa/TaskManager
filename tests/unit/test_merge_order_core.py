"""A container with review on is reviewed, and fixed, on its own branch before its one merge,
and DONE is the one status a merge ends at."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lifecycle_estate import add, gated, git, make_estate, on_branch
from support.schemas import without_step
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import Caps, Cycle, advance, claim, fix_round, next_action
from taskmanager.core.models import Finding, NodeSection
from taskmanager.core.status import (
    IN_STEP,
    ON_TARGET,
    STABLE,
    Action,
    DisplayStatus,
    Event,
    FindingSource,
    Merge,
    Outcome,
    Severity,
    Status,
)
from taskmanager.db import state_registry
from taskmanager.engine.claims import Claims
from taskmanager.web.app import create_app

S = Status
E = Event
APPROVE = Outcome.APPROVE
REJECT = Outcome.REJECT
MERGE_FAILED = Outcome.MERGE_FAILED
CAPS = Caps()
CONTAINER = {"container": True}


def _step(c: Cycle, event: Event | None) -> Cycle:
    """A claim when `event` is None, else `event` on the step `c` holds."""
    return claim(c) if event is None else advance(c, event, CAPS)


def _walk(c: Cycle, *events: Event | None) -> list[Cycle]:
    seen = [c]
    for event in events:
        seen.append(_step(seen[-1], event))
    return seen


def _merged_before_review(path: list[Cycle]) -> bool:
    """Whether a merge was claimed before a review approved or a fix closed."""
    cleared = False
    for c in path:
        if c.status == S.MERGING and not cleared:
            return True
        if (c.status == S.REVIEWED and c.outcome == APPROVE) or c.status == S.FIXED:
            cleared = True
    return False


# Every path a reviewed container takes from READY to DONE: implement is its children's work, so
# its walk starts at the rollup that moves it to IMPLEMENTED.
_CONTAINER_PATHS = {
    "approved": (None, E.APPROVE, None, E.MERGED),
    "rejected then fixed": (None, E.REJECT, None, E.COMPLETE, None, E.MERGED),
    "approved then its merge failed": (
        None,
        E.APPROVE,
        None,
        E.OWN_DEFECT,
        None,
        E.COMPLETE,
        None,
        E.MERGED,
    ),
    "approved with minors": (None, E.APPROVE, None, E.COMPLETE, None, E.MERGED),
    "review released then approved": (None, E.RELEASE, None, E.APPROVE, None, E.MERGED),
}


@pytest.mark.parametrize("name", list(_CONTAINER_PATHS))
def test_a_reviewed_container_merges_only_after_its_review_approves_or_its_fix_closes(
    name: str,
) -> None:
    start = Cycle(S.READY, **CONTAINER, minors=name == "approved with minors")
    assert next_action(start) is None
    implemented = replace(start, status=S.IMPLEMENTED)
    path = [start, *_walk(implemented, *_CONTAINER_PATHS[name])]

    assert path[-1].status == S.DONE
    assert path[2].status == S.REVIEWING
    assert not _merged_before_review(path)


@pytest.mark.parametrize(
    ("cycle", "action"),
    [
        (Cycle(S.IMPLEMENTED), Action.REVIEW),
        (Cycle(S.IMPLEMENTED, **CONTAINER), Action.REVIEW),
        (Cycle(S.IMPLEMENTED, review=False, fix=False), Action.MERGE),
        (Cycle(S.IMPLEMENTED, **CONTAINER, review=False, fix=False), Action.MERGE),
        (Cycle(S.FIXED, **CONTAINER, fix_for=MERGE_FAILED), Action.REVIEW),
        (Cycle(S.FIXED, **CONTAINER, fix_for=MERGE_FAILED, review_cycles=1), Action.MERGE),
        (Cycle(S.FIXED, fix_for=MERGE_FAILED), Action.MERGE),
        (Cycle(S.REVIEWED, **CONTAINER, outcome=MERGE_FAILED), Action.REVIEW),
        (Cycle(S.REVIEWED, **CONTAINER, outcome=MERGE_FAILED, review_cycles=1), Action.FIX),
        (Cycle(S.REVIEWED, outcome=MERGE_FAILED), Action.FIX),
        (
            Cycle(S.REVIEWED, **CONTAINER, outcome=APPROVE, review_cycles=1, minors=True),
            Action.FIX,
        ),
        (Cycle(S.FIXED, **CONTAINER, fix_for=APPROVE, review_cycles=1), Action.MERGE),
        (Cycle(S.REVIEWED, outcome=APPROVE, review_cycles=1, minors=True), Action.MERGE),
        (
            Cycle(S.REVIEWED, outcome=APPROVE, review_cycles=1, minors=True, on_target=True),
            Action.FIX,
        ),
    ],
)
def test_next_action_reviews_a_container_before_any_merge(cycle: Cycle, action: Action) -> None:
    assert next_action(cycle) == action


def test_a_containers_first_review_from_a_fix_counts_as_its_first_round() -> None:
    reviewing = claim(Cycle(S.FIXED, **CONTAINER, fix_for=MERGE_FAILED))
    assert (reviewing.status, reviewing.review_cycles) == (S.REVIEWING, 1)
    released = advance(reviewing, E.RELEASE, CAPS)
    assert (released.status, released.review_cycles) == (S.FIXED, 0)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            Cycle(S.MERGING, **CONTAINER, claimed_from=S.REVIEWED, outcome=APPROVE, minors=True),
            Cycle(S.DONE, **CONTAINER, outcome=APPROVE, minors=True, on_target=True),
        ),
        (
            Cycle(S.MERGING, claimed_from=S.REVIEWED, outcome=APPROVE, minors=True),
            Cycle(S.REVIEWED, outcome=APPROVE, minors=True, on_target=True),
        ),
        (
            Cycle(S.MERGING, claimed_from=S.REVIEWED, outcome=APPROVE, minors=True, fix=False),
            Cycle(S.DONE, outcome=APPROVE, minors=True, fix=False, on_target=True),
        ),
        (
            Cycle(S.MERGING, **CONTAINER, claimed_from=S.IMPLEMENTED, review=False, fix=False),
            Cycle(S.DONE, **CONTAINER, review=False, fix=False, on_target=True),
        ),
    ],
)
def test_a_merge_ends_at_done_unless_a_tasks_minor_fix_is_owed(before: Cycle, after: Cycle) -> None:
    assert advance(before, E.MERGED, CAPS) == after


def test_an_approve_leaves_a_container_reviewed_for_its_merge() -> None:
    reviewing = Cycle(S.REVIEWING, **CONTAINER, claimed_from=S.IMPLEMENTED, review_cycles=1)
    approved = advance(reviewing, E.APPROVE, CAPS)
    assert (approved.status, approved.outcome) == (S.REVIEWED, APPROVE)
    assert next_action(approved) == Action.MERGE


@pytest.mark.parametrize("container", [True, False])
def test_a_rejection_with_fix_off_onto_the_target_fails_for_the_owner(container: bool) -> None:
    reviewing = Cycle(
        S.REVIEWING,
        container=container,
        fix=False,
        onto_target=True,
        claimed_from=S.IMPLEMENTED,
        review_cycles=1,
    )
    rejected = advance(reviewing, E.REJECT, CAPS)
    assert (rejected.status, rejected.resume_at) == (S.FAILED, None)
    assert next_action(rejected) is None


def test_a_rejection_with_fix_off_below_a_parent_still_merges_for_its_review() -> None:
    reviewing = Cycle(
        S.REVIEWING, fix=False, onto_target=False, claimed_from=S.IMPLEMENTED, review_cycles=1
    )
    rejected = advance(reviewing, E.REJECT, CAPS)
    assert (rejected.status, rejected.outcome) == (S.REVIEWED, REJECT)
    assert next_action(rejected) == Action.MERGE


def test_landed_is_no_status_and_done_is_the_one_on_target() -> None:
    assert "LANDED" not in Status.__members__
    assert "LANDED" not in DisplayStatus.__members__
    assert ON_TARGET == frozenset({S.DONE})
    assert all(not s.value.startswith("LAND") for s in STABLE | IN_STEP)


@pytest.mark.parametrize(
    "start",
    [
        Cycle(S.FIXED, **CONTAINER, fix_for=MERGE_FAILED),
        Cycle(S.REVIEWED, **CONTAINER, outcome=MERGE_FAILED),
    ],
)
def test_a_first_review_claimed_from_fixed_rejects_to_its_first_round_fix(start: Cycle) -> None:
    rejected = advance(claim(start), E.REJECT, CAPS)
    assert (rejected.status, rejected.outcome, rejected.review_cycles) == (S.REVIEWED, REJECT, 1)
    assert next_action(rejected) == Action.FIX
    assert fix_round(claim(rejected)) == 1


@pytest.mark.parametrize(
    "fixed",
    [
        Cycle(S.FIXED, **CONTAINER, fix_for=REJECT, review_cycles=1, sensitive=True),
        Cycle(S.FIXED, **CONTAINER, fix_for=APPROVE, review_cycles=1, fix_disputed=True),
        Cycle(S.FIXED, fix_for=MERGE_FAILED, review_cycles=1, sensitive=True),
    ],
)
def test_a_review_of_a_fix_after_a_review_rejects_to_the_owner(fixed: Cycle) -> None:
    rejected = advance(claim(fixed), E.REJECT, CAPS)
    assert (rejected.status, rejected.resume_at) == (S.FAILED, S.REVIEWED)


def _merge_fixed(**flags: bool) -> Cycle:
    """A container whose first review approved and whose merge failed, at FIXED once that merge's
    fix closed."""
    walked = _walk(
        Cycle(S.IMPLEMENTED, **CONTAINER, sensitive=flags.get("sensitive", False)),
        *(None, E.APPROVE, None, E.OWN_DEFECT, None, E.COMPLETE),
    )[-1]
    fixed = replace(walked, fix_disputed=flags.get("fix_disputed", False))
    assert (fixed.status, fixed.fix_for, fixed.review_cycles) == (S.FIXED, MERGE_FAILED, 1)
    return fixed


@pytest.mark.parametrize("flags", [{"sensitive": True}, {"fix_disputed": True}])
def test_a_review_of_a_containers_merge_fix_after_an_approved_review_rejects_to_the_owner(
    flags: dict[str, bool],
) -> None:
    reviewing = claim(_merge_fixed(**flags))
    assert (reviewing.review_cycles, reviewing.review_counted) == (1, False)

    rejected = advance(reviewing, E.REJECT, CAPS)

    assert (rejected.status, rejected.resume_at) == (S.FAILED, S.REVIEWED)


@pytest.mark.parametrize("event", [E.RELEASE, E.EXPIRED, E.RELEASE_BLOCKED])
def test_a_given_back_review_of_a_containers_merge_fix_keeps_its_counted_review(
    event: Event,
) -> None:
    back = advance(claim(_merge_fixed(sensitive=True)), event, CAPS)
    assert (back.status, back.review_cycles, back.review_counted) == (S.FIXED, 1, False)

    rejected = advance(claim(back), E.REJECT, CAPS)

    assert (rejected.status, rejected.resume_at) == (S.FAILED, S.REVIEWED)


@pytest.mark.parametrize(
    ("sensitive", "events"),
    [
        (False, (None, E.APPROVE, None, E.MERGED)),
        (False, (None, E.REJECT, None, E.COMPLETE, None, E.MERGED)),
        (False, (None, E.RELEASE, None, E.APPROVE, None, E.MERGED)),
        (True, (None, E.REJECT, None, E.COMPLETE, None, E.EXPIRED, None, E.APPROVE)),
    ],
)
def test_only_a_review_in_hand_holds_whether_it_counted(
    sensitive: bool, events: tuple[Event | None, ...]
) -> None:
    path = _walk(Cycle(S.IMPLEMENTED, **CONTAINER, sensitive=sensitive), *events)

    assert any(c.review_counted for c in path)
    assert all(c.status == S.REVIEWING for c in path if c.review_counted)


@pytest.mark.parametrize("event", [E.RELEASE, E.EXPIRED, E.RELEASE_BLOCKED])
def test_a_given_back_first_review_of_a_container_from_a_fix_is_counted_again(
    event: Event,
) -> None:
    back = advance(claim(Cycle(S.FIXED, **CONTAINER, fix_for=MERGE_FAILED)), event, CAPS)
    assert (back.status, back.review_cycles) == (S.FIXED, 0)

    reviewing = claim(back)

    assert (reviewing.review_cycles, reviewing.review_counted) == (1, True)


@pytest.mark.parametrize(("review_cycles", "counted"), [(0, True), (1, False)])
def test_the_store_keeps_whether_a_containers_review_from_a_fix_counted(
    tmp_path: Path, review_cycles: int, counted: bool
) -> None:
    claims = _two_repo_plan(
        tmp_path,
        status=S.FIXED,
        fix_for=MERGE_FAILED,
        review_cycles=review_cycles,
        fix_disputed=True,
    )

    root = ["-C", str(claims.root)]
    tm = CliRunner()
    started = json.loads(
        tm.invoke(
            app, ["task", "start", "P", "--agent", "rev", "--session", "s", "--json", *root]
        ).output
    )
    assert started["action"] == "review"

    doc = json.loads(tm.invoke(app, ["task", "get", "P", "--json", *root]).output)
    assert (doc["status"], doc["review_cycles"], doc["review_counted"]) == (
        "REVIEWING",
        review_cycles + 1 if counted else review_cycles,
        counted,
    )
    with TestClient(create_app(claims.root)) as client:
        assert client.get("/api/nodes/P").json()["node"]["review_counted"] is counted
    exported = claims.root.parent / "export"
    assert tm.invoke(app, ["export", str(exported), *root]).exit_code == 0
    plan = next(
        p for f in exported.glob("*.json") for p in json.loads(f.read_text()).get("plans", [])
    )
    assert (plan["status"], plan["review_cycles"]) == ("FIXED", review_cycles)
    token = started["token"]
    released = tm.invoke(app, ["task", "release", "P", "--agent", "rev", "--token", token, *root])
    assert released.exit_code == 0, released.output
    back = claims.nodes.get_node("P")
    assert back is not None
    assert (back.status, back.review_cycles, back.review_counted) == (
        S.FIXED,
        review_cycles,
        False,
    )


def test_a_save_keeps_whether_a_review_counted_and_an_edit_from_before_its_claim_keeps_it(
    tmp_path: Path,
) -> None:
    claims = _two_repo_plan(tmp_path, status=S.FIXED, fix_for=MERGE_FAILED, fix_disputed=True)
    read_before = claims.nodes.get_node("P")
    assert read_before is not None
    assert claims.start("P", "rev", "s").action == Action.REVIEW

    claims.nodes.save_node(read_before.model_copy(update={"title": "renamed"}), keep_cycle=True)
    edited = claims.nodes.get_node("P")
    assert edited is not None
    assert (edited.title, edited.status, edited.review_counted) == ("renamed", S.REVIEWING, True)

    claims.nodes.save_node(edited.model_copy(update={"title": "again"}))
    saved = claims.nodes.get_node("P")
    assert saved is not None
    assert (saved.title, saved.review_counted) == ("again", True)


def test_the_migration_stores_whether_each_review_in_hand_counted_as_its_claim_did(
    estate: Path,
) -> None:
    reviews = {
        "FROM-IMPLEMENTED": ("task", "IMPLEMENTED", None, 1),
        "FROM-REJECT-FIX": ("task", "FIXED", "reject", 1),
        "FROM-MERGE-FIX": ("plan", "FIXED", "merge_failed", 0),
        "FROM-REVIEWED": ("plan", "REVIEWED", None, 0),
    }
    db_file = estate / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, "0005_merge_words")
        for node_id, (kind, claimed_from, fix_for, _) in reviews.items():
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status, claimed_from, fix_for, review_cycles)"
                " VALUES (?, ?, ?, 'REVIEWING', ?, ?, 1)",
                (node_id, kind, node_id, claimed_from, fix_for),
            )
        conn.commit()

    done = CliRunner().invoke(app, ["db", "migrate", "-C", str(estate)])

    assert done.exit_code == 0, done.output
    with closing(sqlite3.connect(db_file)) as conn:
        stored = dict(conn.execute("SELECT id, review_counted FROM nodes").fetchall())
    assert {n: stored[n] for n in reviews} == {n: c for n, (*_, c) in reviews.items()}


def _two_repo_plan(tmp_path: Path, **columns: object) -> Claims:
    """A plan over api and web whose web child merged straight onto the target, so its branch is
    absent there."""
    claims = make_estate(tmp_path, repos=("api", "web"), config=gated("api", "web"))
    add(claims, "P", NodeKind.PLAN, review=True, fix=True, **columns)
    add(claims, "A", parent="P", repo="api", merge=Merge.PARENT, status=S.DONE)
    add(claims, "W", parent="P", repo="web", status=S.DONE)
    return claims


@pytest.mark.parametrize("branch_in_api", [True, False])
@pytest.mark.parametrize("outcome", [REJECT, APPROVE])
def test_a_container_fix_gets_a_worktree_in_every_repository_its_review_read(
    tmp_path: Path, outcome: Outcome, branch_in_api: bool
) -> None:
    claims = _two_repo_plan(tmp_path, status=S.REVIEWED, outcome=outcome, review_cycles=1)
    if outcome == APPROVE:
        claims.nodes.add_finding(
            Finding(
                node_id="P",
                source=FindingSource.REVIEW,
                severity=Severity.MINOR,
                at="web/w.py",
                breaks="the name hides the unit",
            )
        )
    held = on_branch(claims.root / "api", "tm/P", "p.py", "p = 1\n") if branch_in_api else None

    result = claims.start("P", "fixer", "s1")

    assert result.action == Action.FIX
    assert sorted(result.worktrees) == ["api", "web"]
    for repo, tree in result.worktrees.items():
        assert git(Path(tree), "rev-parse", "--abbrev-ref", "HEAD") == "tm/P"
        assert git(claims.root / repo, "branch", "--list", "tm/P@*") == ""
    web = claims.root / "web"
    assert git(web, "rev-parse", "tm/P") == git(web, "rev-parse", "origin/main")
    if held is not None:
        git(claims.root / "api", "merge-base", "--is-ancestor", held, "tm/P")


def test_a_containers_review_reads_its_branch_against_the_target_with_no_branch_cut(
    tmp_path: Path,
) -> None:
    claims = _two_repo_plan(tmp_path, status=S.IMPLEMENTED)
    on_branch(claims.root / "api", "tm/P", "p.py", "p = 1\n")
    claims.nodes.save_section(
        NodeSection(
            node_id="P",
            section_key="merge",
            ordinal=1,
            header="merge",
            content="squash: web aaa1111",
        )
    )
    refs = {r: git(claims.root / r, "for-each-ref", "--format=%(refname)") for r in ("api", "web")}

    got = CliRunner().invoke(
        app,
        ["task", "start", "P", "--agent", "reviewer", "--session", "s1", "--json"]
        + ["-C", str(claims.root)],
    )

    doc = json.loads(got.output)
    assert (doc["action"], doc["branch"], doc["repos"]) == ("review", "tm/P", ["api", "web"])
    assert doc["bases"] == {"api": "main", "web": "main"}
    assert (doc["worktree"], doc["worktrees"]) == (None, {})
    assert "squashes" not in doc
    assert {
        r: git(claims.root / r, "for-each-ref", "--format=%(refname)") for r in ("api", "web")
    } == refs


def test_the_status_check_of_a_fresh_estate_refuses_landed() -> None:
    conn = sqlite3.connect(":memory:")
    state_registry.create(conn)
    conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('T', 'task', 't')")
    for column in ("status", "resume_at"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"UPDATE nodes SET {column} = 'LANDED' WHERE id = 'T'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE nodes SET status = 'REVIEWING', claimed_from = 'LANDED' WHERE id = 'T'"
        )


def test_a_reset_to_landed_gets_the_parsers_own_error(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app, ["task", "reset", "T", "--to", "LANDED", "--note", "n", "-C", str(tmp_path)]
    )
    assert result.exit_code == 2
    assert "Invalid value" in result.output
