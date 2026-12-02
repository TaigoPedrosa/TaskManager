"""The full seed's CLI writes, read back through `events_in` and `GET /api/events` as event views."""

import importlib.util
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from taskmanager.web.app import create_app

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"

# (id, command, node, type, title, run, body): the run is the step open on the node, else None.
# The body of h41 is the fix's commit, which only the seeded repository knows.
CLOSING_COMMIT = ["<tip of tm/S1-P1-landed>"]

EXPECTED = [
    ("h1", "init", None, "edits", "Estate initialized", None, []),
    ("h2", "config set", None, "edits", "Config `repos.core.gates.main.command` set", None, []),
    ("h3", "config set", None, "edits", "Config `worktree_dir` set", None, []),
    ("h4", "spec_add", "S1", "edits", "Spec added", None, ["Seeded estate"]),
    ("h5", "plan_add", "S1-P1", "edits", "Plan added", None, ["Reports"]),
    ("h6", "config set", None, "edits", "Config `archive.automatically_after_hours` set", None, []),
    ("h7", "task_add", "S1-P1-held", "edits", "Task added", None, ["Held by a lapsed lease"]),
    ("h8", "task_add", "S1-P1-landed", "edits", "Task added", None, ["Landed report totals"]),
    ("h9", "task_add", "S1-P1-implementing", "edits", "Task added", None, ["Implementing now"]),
    (
        "h10",
        "task_add",
        "S1-P1-reviewing",
        "edits",
        "Task added",
        None,
        ["Reviewing on the strong tier"],
    ),
    (
        "h11",
        "task update",
        "S1-P1-reviewing",
        "edits",
        "Updated",
        None,
        ["`frontmatter.review_models`"],
    ),
    ("h12", "task_add", "S1-P1-fixing", "edits", "Task added", None, ["Fixing an open finding"]),
    ("h13", "task_add", "S1-P1-merging", "edits", "Task added", None, ["Merging"]),
    ("h14", "task_add", "S1-P1-failing", "edits", "Task added", None, ["Failing its step"]),
    ("h15", "task_add", "S1-P1-queued", "edits", "Task added", None, ["Queued for merge"]),
    ("h16", "task_add", "S1-P1-blocked", "edits", "Task added", None, ["Blocked by a task"]),
    ("h17", "task_add", "S1-P1-waiting", "edits", "Task added", None, ["Waiting on a decision"]),
    ("h18", "task_add", "S1-P1-ready", "edits", "Task added", None, ["Ready"]),
    (
        "h19",
        "task_add",
        "S1-P1-overlap",
        "edits",
        "Task added",
        None,
        ["Shares a file with a started task"],
    ),
    (
        "h20",
        "task update",
        "S1-P1-implementing",
        "edits",
        "Updated",
        None,
        ["`frontmatter.declared_files`"],
    ),
    (
        "h21",
        "task update",
        "S1-P1-overlap",
        "edits",
        "Updated",
        None,
        ["`frontmatter.declared_files`"],
    ),
    ("h22", "plan_add", "S1-P2", "edits", "Plan added", None, ["Follow-up"]),
    (
        "h23",
        "task depends",
        "S1-P2",
        "edits",
        "Dependencies changed",
        None,
        ["+ `S1-P1-implementing`"],
    ),
    ("h24", "task_add", "S1-P2-inherited", "edits", "Task added", None, ["Inherits a plan's edge"]),
    (
        "h25",
        "verification_add",
        "S1-P1-ready",
        "edits",
        "Verification added",
        None,
        ["file_exists `shared.txt`"],
    ),
    (
        "h26",
        "condition_add",
        "S1-P1-blocked",
        "edits",
        "Condition 1 added",
        None,
        ["the release freeze lifts"],
    ),
    ("h27", "attach", "S1-P1-ready", "edits", "Attached `75cb4bf066221fd3.txt`", None, []),
    (
        "h28",
        "task start",
        "S1-P1-held",
        "steps",
        "Implement started",
        "h28",
        ["Claimed by `agent-held` on sonnet."],
    ),
    (
        "h29",
        "task start",
        "S1-P1-implementing",
        "steps",
        "Implement started",
        "h29",
        ["Claimed by `agent-i` on sonnet."],
    ),
    (
        "h30",
        "task start",
        "S1-P1-merging",
        "steps",
        "Implement started",
        "h30",
        ["Claimed by `agent-m` on sonnet."],
    ),
    ("h31", "task complete", "S1-P1-merging", "steps", "Implement closed", "h30", []),
    (
        "h32",
        "task start",
        "S1-P1-merging",
        "steps",
        "Review started",
        "h32",
        ["Claimed by `reviewer` on sonnet."],
    ),
    ("h33", "task review", "S1-P1-merging", "steps", "Review approved", "h32", []),
    (
        "h34",
        "task start",
        "S1-P1-landed",
        "steps",
        "Implement started",
        "h34",
        ["Claimed by `agent-a` on sonnet."],
    ),
    (
        "h35",
        "note add",
        "S1-P1-landed",
        "notes",
        "Note 1 added",
        "h34",
        ["Totals sum the rows the sources report."],
    ),
    ("h36", "task complete", "S1-P1-landed", "steps", "Implement closed", "h34", []),
    (
        "h37",
        "task start",
        "S1-P1-landed",
        "steps",
        "Review started",
        "h37",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h38",
        "finding add",
        "S1-P1-landed",
        "findings",
        "Finding 1 filed, blocking",
        "h37",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h39",
        "task review",
        "S1-P1-landed",
        "steps",
        "Review rejected",
        "h37",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h40",
        "task start",
        "S1-P1-landed",
        "steps",
        "Fix started",
        "h40",
        ["Claimed by `agent-b` on sonnet."],
    ),
    (
        "h41",
        "finding closed",
        "S1-P1-landed",
        "findings",
        "Finding 1 closed",
        "h40",
        CLOSING_COMMIT,
    ),
    ("h42", "task complete", "S1-P1-landed", "steps", "Fix closed", "h40", []),
    (
        "h43",
        "task start",
        "S1-P1-landed",
        "steps",
        "Merge started",
        "h43",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h44", "section_set", "S1-P1-landed", "edits", "Section merge set", "h43", []),
    ("h45", "job land", "S1-P1-landed", "landings", "Landed", "h43", []),
    (
        "h46",
        "task start",
        "S1-P1-merging",
        "steps",
        "Merge started",
        "h46",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h47", "job parked", "S1-P1-merging", "landings", "Landing parked", "h46", ["conflict"]),
    (
        "h48",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Implement started",
        "h48",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h49", "task complete", "S1-P1-reviewing", "steps", "Implement closed", "h48", []),
    (
        "h50",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Review started",
        "h50",
        ["Claimed by `reviewer` on opus."],
    ),
    (
        "h51",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Implement started",
        "h51",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h52", "task complete", "S1-P1-fixing", "steps", "Implement closed", "h51", []),
    (
        "h53",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Review started",
        "h53",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h54",
        "finding add",
        "S1-P1-fixing",
        "findings",
        "Finding 1 filed, blocking",
        "h53",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h55",
        "task review",
        "S1-P1-fixing",
        "steps",
        "Review rejected",
        "h53",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h56",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Fix started",
        "h56",
        ["Claimed by `agent-f` on sonnet."],
    ),
    (
        "h57",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started",
        "h57",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h58", "task release", "S1-P1-failing", "steps", "Released", "h57", []),
    (
        "h59",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 2",
        "h59",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h60", "task release", "S1-P1-failing", "steps", "Released", "h59", []),
    (
        "h61",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 3",
        "h61",
        ["Claimed by `agent-x` on sonnet."],
    ),
    (
        "h62",
        "decision_add",
        "decision-D1",
        "decisions",
        "Decision raised",
        None,
        ["S1-P1-failing failed: abandon, or investigate?"],
    ),
    ("h63", "task release", "S1-P1-failing", "steps", "Released", "h61", []),
    (
        "h64",
        "task start",
        "S1-P1-queued",
        "steps",
        "Implement started",
        "h64",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h65", "task complete", "S1-P1-queued", "steps", "Implement closed", "h64", []),
    (
        "h66",
        "decision_add",
        "decision-keep",
        "decisions",
        "Decision raised",
        None,
        ["Which sources does the report keep?"],
    ),
    (
        "h67",
        "decision_add",
        "decision-date",
        "decisions",
        "Decision raised",
        None,
        ["Which date does the report show?"],
    ),
    ("h68", "decision_answer", "decision-date", "decisions", "Decision answered: end", None, []),
    (
        "h69",
        "decision_add",
        "decision-round",
        "decisions",
        "Decision raised",
        None,
        ["Should totals round?"],
    ),
    (
        "h70",
        "decision_withdraw",
        "decision-round",
        "decisions",
        "Decision withdrawn",
        None,
        ["Settled by the data format."],
    ),
    ("a1", "spec_add", "OLD", "edits", "Spec added", None, ["Old spec"]),
    ("a2", "plan_add", "OLD-P", "edits", "Plan added", None, ["Old plan"]),
    ("a3", "task_add", "OLD-P-t", "edits", "Task added", None, ["Old task"]),
    (
        "a4",
        "task start",
        "OLD-P-t",
        "steps",
        "Implement started",
        "a4",
        ["Claimed by `agent-old` on sonnet."],
    ),
    ("a5", "task release", "OLD-P-t", "steps", "Released", "a4", []),
    ("h76", "section_set", "OLD-P-t", "edits", "Section abandonment set", None, []),
    ("a6", "rollup", "OLD-P", "steps", "Rolled up to ABANDONED", None, []),
    ("a7", "rollup", "OLD", "steps", "Rolled up to ABANDONED", None, []),
    ("a8", "task abandon", "OLD-P-t", "steps", "Abandoned", None, []),
    (
        "h80",
        "verification_run",
        "S1-P1-ready",
        "checks",
        "Verification passed",
        None,
        ["1 checks."],
    ),
    ("h81", "spec_add", "S2", "edits", "Spec added", None, ["Reviewed spec"]),
    ("h82", "plan_add", "S2-P", "edits", "Plan added", None, ["Reviewed plan"]),
    ("h83", "task_add", "S2-P-t", "edits", "Task added", None, ["Lands with its spec"]),
    (
        "h84",
        "task start",
        "S2-P-t",
        "steps",
        "Implement started",
        "h84",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h85", "task complete", "S2-P-t", "steps", "Implement closed", "h84", []),
    (
        "h86",
        "task start",
        "S2-P-t",
        "steps",
        "Merge started",
        "h86",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h87", "section_set", "S2-P-t", "edits", "Section merge set", "h86", []),
    ("h88", "rollup", "S2-P", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h89", "job land", "S2-P-t", "landings", "Landed", "h86", []),
    (
        "h90",
        "task start",
        "S2-P",
        "steps",
        "Merge started",
        "h90",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h91", "section_set", "S2-P", "edits", "Section merge set", "h90", []),
    ("h92", "rollup", "S2", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h93", "job land", "S2-P", "landings", "Landed", "h90", []),
    (
        "h94",
        "task start",
        "S2",
        "steps",
        "Merge started",
        "h94",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h95", "section_set", "S2", "edits", "Section merge set", "h94", []),
    ("h96", "job land", "S2", "landings", "Landed", "h94", []),
    (
        "h97",
        "task start",
        "S2",
        "steps",
        "Review started",
        "h97",
        ["Claimed by `reviewer` on sonnet."],
    ),
    ("h98", "plan_add", "S1-P3", "edits", "Plan added", None, ["Landing"]),
    ("h99", "task_add", "S1-P3-t", "edits", "Task added", None, ["Lands with its plan"]),
    (
        "h100",
        "task start",
        "S1-P3-t",
        "steps",
        "Implement started",
        "h100",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h101", "task complete", "S1-P3-t", "steps", "Implement closed", "h100", []),
    (
        "h102",
        "task start",
        "S1-P3-t",
        "steps",
        "Merge started",
        "h102",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h103", "section_set", "S1-P3-t", "edits", "Section merge set", "h102", []),
    ("h104", "rollup", "S1-P3", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h105", "job land", "S1-P3-t", "landings", "Landed", "h102", []),
    ("h106", "config set", None, "edits", "Config `repos.core.gates.parent.command` set", None, []),
    (
        "h107",
        "task start",
        "S1-P3",
        "steps",
        "Merge started",
        "h107",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h108", "config set", None, "edits", "Config `lease_ttl` set", None, []),
]

pytestmark = pytest.mark.xdist_group("seeded-estate")

ARCHIVED = {"OLD", "OLD-P", "OLD-P-t"}


@pytest.fixture(scope="module")
def seeded(
    fresh_full_root: Callable[[], Path],
) -> tuple[dict[str, Any], TestClient]:
    root = fresh_full_root()
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tip = subprocess.run(
        ["git", "-C", str(root / "core"), "rev-parse", "tm/S1-P1-landed"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    CLOSING_COMMIT[:] = [tip]
    return module.document(root)["events"], TestClient(create_app(root))


def window(seeded: tuple[dict[str, Any], TestClient]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = seeded[1].get("/api/events").json()["events"]
    return events


def test_each_cli_write_yields_one_event_with_its_type_title_and_run(
    seeded: tuple[dict[str, Any], TestClient],
) -> None:
    got = {
        e["id"]: (e["id"], e["cmd"], e["node"], e["type"], e["title"], e["run"], e["body"])
        for e in window(seeded)
    }

    assert got == {row[0]: row for row in EXPECTED}
    assert len(window(seeded)) == len(EXPECTED)


def test_the_window_over_http_is_the_one_events_in_returns(
    seeded: tuple[dict[str, Any], TestClient],
) -> None:
    direct, client = seeded
    body = client.get("/api/events").json()

    assert body["total"] == direct["total"] == len(EXPECTED)
    assert body["events"] == [dict(e) for e in direct["events"]]


def test_a_finding_and_a_note_carry_the_text_the_cli_recorded(
    seeded: tuple[dict[str, Any], TestClient],
) -> None:
    by_id = {e["id"]: e for e in window(seeded)}

    assert by_id["h35"]["body"] == ["Totals sum the rows the sources report."]
    assert by_id["h38"]["body"] == ["The total drops the sources whose date did not change."]
    assert by_id["h54"]["body"] == ["The report omits the sources whose date did not change."]


def test_the_archived_specs_events_carry_a_ids_and_its_hot_section_rows_land_on_its_node(
    seeded: tuple[dict[str, Any], TestClient],
) -> None:
    events = window(seeded)
    cold = [e for e in events if e["id"].startswith("a")]
    sections = [e for e in events if e["cmd"] == "section_set" and e["node"] in ARCHIVED]

    assert {e["node"] for e in cold} == ARCHIVED
    assert [e["id"] for e in sections] == ["h76"]
    assert sections[0]["node"] == "OLD-P-t"
    assert all(e["id"].startswith("h") for e in events if e["node"] not in ARCHIVED)


def test_every_id_a_window_returned_reads_back_as_the_same_event(
    seeded: tuple[dict[str, Any], TestClient],
) -> None:
    client = seeded[1]
    events = window(seeded)

    assert len(events) == len(EXPECTED)
    for e in events:
        assert client.get("/api/events", params={"id": e["id"]}).json() == e
