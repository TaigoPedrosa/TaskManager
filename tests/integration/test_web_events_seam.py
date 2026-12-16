"""The full seed's CLI writes, read back through `events_in` and `GET /api/events` as event views."""

import gc
import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from taskmanager.web.app import create_app

# (id, command, node, type, title, run, body): the run is the step open on the node, else None.
# The body of h43 is the fix's commit, which only the seeded repository knows.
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
    ("h15", "task_add", "S1-P1-owed", "edits", "Task added", None, ["Owing an investigation"]),
    (
        "h16",
        "task_add",
        "S1-P1-investigating",
        "edits",
        "Task added",
        None,
        ["Under investigation"],
    ),
    ("h17", "task_add", "S1-P1-queued", "edits", "Task added", None, ["Queued for merge"]),
    ("h18", "task_add", "S1-P1-blocked", "edits", "Task added", None, ["Blocked by a task"]),
    ("h19", "task_add", "S1-P1-waiting", "edits", "Task added", None, ["Waiting on a decision"]),
    ("h20", "task_add", "S1-P1-ready", "edits", "Task added", None, ["Ready"]),
    (
        "h21",
        "task_add",
        "S1-P1-overlap",
        "edits",
        "Task added",
        None,
        ["Shares a file with a started task"],
    ),
    (
        "h22",
        "task update",
        "S1-P1-implementing",
        "edits",
        "Updated",
        None,
        ["`frontmatter.declared_files`"],
    ),
    (
        "h23",
        "task update",
        "S1-P1-overlap",
        "edits",
        "Updated",
        None,
        ["`frontmatter.declared_files`"],
    ),
    ("h24", "plan_add", "S1-P2", "edits", "Plan added", None, ["Follow-up"]),
    (
        "h25",
        "task depends",
        "S1-P2",
        "edits",
        "Dependencies changed",
        None,
        ["+ `S1-P1-implementing`"],
    ),
    ("h26", "task_add", "S1-P2-inherited", "edits", "Task added", None, ["Inherits a plan's edge"]),
    (
        "h27",
        "verification_add",
        "S1-P1-ready",
        "edits",
        "Verification added",
        None,
        ["file_exists `shared.txt`"],
    ),
    (
        "h28",
        "condition_add",
        "S1-P1-blocked",
        "edits",
        "Condition 1 added",
        None,
        ["the release freeze lifts"],
    ),
    ("h29", "attach", "S1-P1-ready", "edits", "Attached `75cb4bf066221fd3.txt`", None, []),
    (
        "h30",
        "task start",
        "S1-P1-held",
        "steps",
        "Implement started",
        "h30",
        ["Claimed by `agent-held` on sonnet."],
    ),
    (
        "h31",
        "task start",
        "S1-P1-implementing",
        "steps",
        "Implement started",
        "h31",
        ["Claimed by `agent-i` on sonnet."],
    ),
    (
        "h32",
        "task start",
        "S1-P1-merging",
        "steps",
        "Implement started",
        "h32",
        ["Claimed by `agent-m` on sonnet."],
    ),
    ("h33", "task complete", "S1-P1-merging", "steps", "Implement closed", "h32", []),
    (
        "h34",
        "task start",
        "S1-P1-merging",
        "steps",
        "Review started",
        "h34",
        ["Claimed by `reviewer` on sonnet."],
    ),
    ("h35", "task review", "S1-P1-merging", "steps", "Review approved", "h34", []),
    (
        "h36",
        "task start",
        "S1-P1-landed",
        "steps",
        "Implement started",
        "h36",
        ["Claimed by `agent-a` on sonnet."],
    ),
    (
        "h37",
        "note add",
        "S1-P1-landed",
        "notes",
        "Note 1 added",
        "h36",
        ["Totals sum the rows the sources report."],
    ),
    ("h38", "task complete", "S1-P1-landed", "steps", "Implement closed", "h36", []),
    (
        "h39",
        "task start",
        "S1-P1-landed",
        "steps",
        "Review started",
        "h39",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h40",
        "finding add",
        "S1-P1-landed",
        "findings",
        "Finding 1 filed, blocking",
        "h39",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h41",
        "task review",
        "S1-P1-landed",
        "steps",
        "Review rejected",
        "h39",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h42",
        "task start",
        "S1-P1-landed",
        "steps",
        "Fix started",
        "h42",
        ["Claimed by `agent-b` on sonnet."],
    ),
    (
        "h43",
        "finding closed",
        "S1-P1-landed",
        "findings",
        "Finding 1 closed",
        "h42",
        CLOSING_COMMIT,
    ),
    ("h44", "task complete", "S1-P1-landed", "steps", "Fix closed", "h42", []),
    (
        "h45",
        "task start",
        "S1-P1-landed",
        "steps",
        "Merge started",
        "h45",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h46", "section_append", "S1-P1-landed", "edits", "Entry added to section merge", "h45", []),
    ("h47", "job merge", "S1-P1-landed", "merges", "Merged", "h45", []),
    (
        "h48",
        "task start",
        "S1-P1-merging",
        "steps",
        "Merge started",
        "h48",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h49", "job parked", "S1-P1-merging", "merges", "Merge parked", "h48", ["unattributed"]),
    (
        "h50",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Implement started",
        "h50",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h51", "task complete", "S1-P1-reviewing", "steps", "Implement closed", "h50", []),
    (
        "h52",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Review started",
        "h52",
        ["Claimed by `reviewer` on opus."],
    ),
    (
        "h53",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Implement started",
        "h53",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h54", "task complete", "S1-P1-fixing", "steps", "Implement closed", "h53", []),
    (
        "h55",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Review started",
        "h55",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h56",
        "finding add",
        "S1-P1-fixing",
        "findings",
        "Finding 1 filed, blocking",
        "h55",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h57",
        "task review",
        "S1-P1-fixing",
        "steps",
        "Review rejected",
        "h55",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h58",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Fix started",
        "h58",
        ["Claimed by `agent-f` on sonnet."],
    ),
    (
        "h59",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started",
        "h59",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h60", "task release", "S1-P1-failing", "steps", "Released", "h59", []),
    (
        "h61",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 2",
        "h61",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h62", "task release", "S1-P1-failing", "steps", "Released", "h61", []),
    (
        "h63",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 3",
        "h63",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h64", "task release", "S1-P1-failing", "steps", "Released", "h63", []),
    (
        "h65",
        "task start",
        "S1-P1-failing",
        "steps",
        "Investigate started",
        "h65",
        ["Claimed by `agent-y` on opus."],
    ),
    (
        "h66",
        "decision_add",
        "decision-D1",
        "decisions",
        "Decision raised",
        None,
        ["S1-P1-failing failed: investigate, or reopen with your own answer?"],
    ),
    ("h67", "task release", "S1-P1-failing", "steps", "Released", "h65", []),
    (
        "h68",
        "task start",
        "S1-P1-owed",
        "steps",
        "Implement started",
        "h68",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h69", "task release", "S1-P1-owed", "steps", "Released", "h68", []),
    (
        "h70",
        "task start",
        "S1-P1-owed",
        "steps",
        "Implement started, round 2",
        "h70",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h71", "task release", "S1-P1-owed", "steps", "Released", "h70", []),
    (
        "h72",
        "task start",
        "S1-P1-owed",
        "steps",
        "Implement started, round 3",
        "h72",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h73", "task release", "S1-P1-owed", "steps", "Released", "h72", []),
    (
        "h74",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Implement started",
        "h74",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h75", "task release", "S1-P1-investigating", "steps", "Released", "h74", []),
    (
        "h76",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Implement started, round 2",
        "h76",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h77", "task release", "S1-P1-investigating", "steps", "Released", "h76", []),
    (
        "h78",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Implement started, round 3",
        "h78",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h79", "task release", "S1-P1-investigating", "steps", "Released", "h78", []),
    (
        "h80",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Investigate started",
        "h80",
        ["Claimed by `agent-y` on opus."],
    ),
    (
        "h81",
        "task start",
        "S1-P1-queued",
        "steps",
        "Implement started",
        "h81",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h82", "task complete", "S1-P1-queued", "steps", "Implement closed", "h81", []),
    (
        "h83",
        "decision_add",
        "decision-keep",
        "decisions",
        "Decision raised",
        None,
        ["Which sources does the report keep?"],
    ),
    (
        "h84",
        "decision_add",
        "decision-date",
        "decisions",
        "Decision raised",
        None,
        ["Which date does the report show?"],
    ),
    ("h85", "decision_answer", "decision-date", "decisions", "Decision answered: end", None, []),
    (
        "h86",
        "decision_add",
        "decision-round",
        "decisions",
        "Decision raised",
        None,
        ["Should totals round?"],
    ),
    (
        "h87",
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
    ("h93", "section_append", "OLD-P-t", "edits", "Entry added to section abandonment", None, []),
    ("a6", "rollup", "OLD-P", "steps", "Rolled up to ABANDONED", None, []),
    ("a7", "rollup", "OLD", "steps", "Rolled up to ABANDONED", None, []),
    ("a8", "task abandon", "OLD-P-t", "steps", "Abandoned", None, []),
    ("h97", "spec_add", "FIN", "edits", "Spec added", None, ["Finished spec"]),
    ("h98", "plan_add", "FIN-P", "edits", "Plan added", None, ["Finished plan"]),
    ("h99", "task_add", "FIN-P-t", "edits", "Task added", None, ["Merged"]),
    ("h100", "task_add", "FIN-P-d", "edits", "Task added", None, ["Set aside"]),
    ("h101", "task_add", "FIN-P-s", "edits", "Task added", None, ["Replaced"]),
    ("h102", "section_append", "FIN-P-d", "edits", "Entry added to section deferral", None, []),
    ("h103", "task defer", "FIN-P-d", "steps", "Deferred", None, []),
    ("h104", "task_supersede", "FIN-P-s", "edits", "Superseded by `FIN-P-t`", None, []),
    (
        "h105",
        "task start",
        "FIN-P-t",
        "steps",
        "Implement started",
        "h105",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h106", "task complete", "FIN-P-t", "steps", "Implement closed", "h105", []),
    (
        "h107",
        "task start",
        "FIN-P-t",
        "steps",
        "Merge started",
        "h107",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h108", "section_append", "FIN-P-t", "edits", "Entry added to section merge", "h107", []),
    ("h109", "rollup", "FIN-P", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h110", "job merge", "FIN-P-t", "merges", "Merged", "h107", []),
    (
        "h111",
        "task start",
        "FIN-P",
        "steps",
        "Merge started",
        "h111",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h112", "section_append", "FIN-P", "edits", "Entry added to section merge", "h111", []),
    ("h113", "rollup", "FIN", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h114", "job merge", "FIN-P", "merges", "Merged", "h111", []),
    (
        "h115",
        "task start",
        "FIN",
        "steps",
        "Merge started",
        "h115",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h116", "section_append", "FIN", "edits", "Entry added to section merge", "h115", []),
    ("h117", "job merge", "FIN", "merges", "Merged", "h115", []),
    (
        "h118",
        "verification_run",
        "S1-P1-ready",
        "checks",
        "Verification passed",
        None,
        ["1 checks, 0 cached, 0.0 s."],
    ),
    ("h119", "spec_add", "S2", "edits", "Spec added", None, ["Reviewed spec"]),
    ("h120", "plan_add", "S2-P", "edits", "Plan added", None, ["Reviewed plan"]),
    ("h121", "task_add", "S2-P-t", "edits", "Task added", None, ["Lands with its spec"]),
    (
        "h122",
        "task start",
        "S2-P-t",
        "steps",
        "Implement started",
        "h122",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h123", "task complete", "S2-P-t", "steps", "Implement closed", "h122", []),
    (
        "h124",
        "task start",
        "S2-P-t",
        "steps",
        "Merge started",
        "h124",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h125", "section_append", "S2-P-t", "edits", "Entry added to section merge", "h124", []),
    ("h126", "rollup", "S2-P", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h127", "job merge", "S2-P-t", "merges", "Merged", "h124", []),
    (
        "h128",
        "task start",
        "S2-P",
        "steps",
        "Merge started",
        "h128",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h129", "section_append", "S2-P", "edits", "Entry added to section merge", "h128", []),
    ("h130", "rollup", "S2", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h131", "job merge", "S2-P", "merges", "Merged", "h128", []),
    (
        "h135",
        "task start",
        "S2",
        "steps",
        "Review started",
        "h135",
        ["Claimed by `reviewer` on opus."],
    ),
    ("h136", "plan_add", "S1-P3", "edits", "Plan added", None, ["Landing"]),
    ("h137", "task_add", "S1-P3-t", "edits", "Task added", None, ["Lands with its plan"]),
    (
        "h138",
        "task start",
        "S1-P3-t",
        "steps",
        "Implement started",
        "h138",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h139", "task complete", "S1-P3-t", "steps", "Implement closed", "h138", []),
    (
        "h140",
        "task start",
        "S1-P3-t",
        "steps",
        "Merge started",
        "h140",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h141", "section_append", "S1-P3-t", "edits", "Entry added to section merge", "h140", []),
    ("h142", "rollup", "S1-P3", "steps", "Rolled up to IMPLEMENTED", None, []),
    ("h143", "job merge", "S1-P3-t", "merges", "Merged", "h140", []),
    ("h144", "config set", None, "edits", "Config `repos.core.gates.parent.command` set", None, []),
    (
        "h145",
        "task start",
        "S1-P3",
        "steps",
        "Merge started",
        "h145",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h146", "config set", None, "edits", "Config `lease_ttl` set", None, []),
    ("h147", "config set", None, "edits", "Config `dispatch.slots` set", None, []),
]

ARCHIVED = {"OLD", "OLD-P", "OLD-P-t"}

Seeded = tuple[dict[str, Any], TestClient]


@pytest.fixture(scope="module")
def seeded(
    built_variant: Callable[[str], Path], seeded_copies: Callable[[str], Path]
) -> Iterator[Seeded]:
    root = seeded_copies("full")
    tip = subprocess.run(
        ["git", "-C", str(root / "core"), "rev-parse", "tm/S1-P1-landed"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    CLOSING_COMMIT[:] = [tip]
    built = built_variant("full")
    document = (built / "seed.json").read_text().replace((built / "root").read_text(), str(root))
    with TestClient(create_app(root)) as client:
        yield json.loads(document)["events"], client
    gc.collect()


def window(seeded: Seeded) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = seeded[1].get("/api/events").json()["events"]
    return sorted(events, key=lambda e: (e["id"][0], int(e["id"][1:])))


def shape(rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """What each event says, in no order: a landing's `job merge` event is written after the job
    leaves `running`, so it and the next CLI write take either id, and an id says nothing else.
    A run names the event that started it."""
    started = {row[0]: row[1:5] for row in rows}
    return sorted((*row[1:5], started.get(row[5]), tuple(row[6])) for row in rows)


def test_each_cli_write_yields_one_event_with_its_type_title_and_run(seeded: Seeded) -> None:
    events = window(seeded)
    got = [
        (e["id"], e["cmd"], e["node"], e["type"], e["title"], e["run"], e["body"]) for e in events
    ]

    assert shape(got) == shape(EXPECTED)
    assert len({e["id"] for e in events}) == len(EXPECTED)
    assert {e["node"] for e in events if e["id"].startswith("a")} == ARCHIVED
    sections = [e for e in events if e["cmd"] == "section_append" and e["node"] in ARCHIVED]
    assert [(e["id"][0], e["node"]) for e in sections] == [("h", "OLD-P-t")]


def test_the_window_over_http_is_the_one_events_in_returns(seeded: Seeded) -> None:
    direct, client = seeded
    body = client.get("/api/events").json()

    assert body["total"] == direct["total"] == len(EXPECTED)
    assert body["events"] == [dict(e) for e in direct["events"]]


def test_an_id_a_window_returned_reads_back_as_the_same_event(seeded: Seeded) -> None:
    events = window(seeded)

    for e in (events[0], events[-1], next(e for e in events if e["id"].startswith("a"))):
        assert seeded[1].get("/api/events", params={"id": e["id"]}).json() == e


def test_the_seeded_end_events_carry_their_end_states(seeded: Seeded) -> None:
    got = {(e["cmd"], e["node"]): e["state"] for e in window(seeded)}

    assert got[("task abandon", "OLD-P-t")] == "abandoned"
    assert got[("rollup", "OLD-P")] == "abandoned"
    assert got[("rollup", "OLD")] == "abandoned"
    assert got[("task defer", "FIN-P-d")] == "deferred"
    assert got[("task_supersede", "FIN-P-s")] == "superseded"
