"""The full seed's CLI writes, read back through `events_in` and `GET /api/events` as event views."""

import importlib.util
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from taskmanager.web.app import create_app

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"

# (id, command, node, type, title, run, body): the run is the step open on the node, else None.
# The body of h37 is the fix's commit, which only the seeded repository knows.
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
        "verification_add",
        "S1-P1-ready",
        "edits",
        "Verification added",
        None,
        ["file_exists `shared.txt`"],
    ),
    (
        "h22",
        "condition_add",
        "S1-P1-blocked",
        "edits",
        "Condition 1 added",
        None,
        ["the release freeze lifts"],
    ),
    ("h23", "attach", "S1-P1-ready", "edits", "Attached `75cb4bf066221fd3.txt`", None, []),
    (
        "h24",
        "task start",
        "S1-P1-held",
        "steps",
        "Implement started",
        "h24",
        ["Claimed by `agent-held` on sonnet."],
    ),
    (
        "h25",
        "task start",
        "S1-P1-implementing",
        "steps",
        "Implement started",
        "h25",
        ["Claimed by `agent-i` on sonnet."],
    ),
    (
        "h26",
        "task start",
        "S1-P1-merging",
        "steps",
        "Implement started",
        "h26",
        ["Claimed by `agent-m` on sonnet."],
    ),
    ("h27", "task complete", "S1-P1-merging", "steps", "Implement closed", "h26", []),
    (
        "h28",
        "task start",
        "S1-P1-merging",
        "steps",
        "Review started",
        "h28",
        ["Claimed by `reviewer` on sonnet."],
    ),
    ("h29", "task review", "S1-P1-merging", "steps", "Review approved", "h28", []),
    (
        "h30",
        "task start",
        "S1-P1-landed",
        "steps",
        "Implement started",
        "h30",
        ["Claimed by `agent-a` on sonnet."],
    ),
    (
        "h31",
        "note add",
        "S1-P1-landed",
        "notes",
        "Note 1 added",
        "h30",
        ["Totals sum the rows the sources report."],
    ),
    ("h32", "task complete", "S1-P1-landed", "steps", "Implement closed", "h30", []),
    (
        "h33",
        "task start",
        "S1-P1-landed",
        "steps",
        "Review started",
        "h33",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h34",
        "finding add",
        "S1-P1-landed",
        "findings",
        "Finding 1 filed, blocking",
        "h33",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h35",
        "task review",
        "S1-P1-landed",
        "steps",
        "Review rejected",
        "h33",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h36",
        "task start",
        "S1-P1-landed",
        "steps",
        "Fix started",
        "h36",
        ["Claimed by `agent-b` on sonnet."],
    ),
    (
        "h37",
        "finding closed",
        "S1-P1-landed",
        "findings",
        "Finding 1 closed",
        "h36",
        CLOSING_COMMIT,
    ),
    ("h38", "task complete", "S1-P1-landed", "steps", "Fix closed", "h36", []),
    (
        "h39",
        "task start",
        "S1-P1-landed",
        "steps",
        "Merge started",
        "h39",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h40", "section_set", "S1-P1-landed", "edits", "Section merge set", "h39", []),
    ("h41", "job land", "S1-P1-landed", "landings", "Landed", "h39", []),
    (
        "h42",
        "task start",
        "S1-P1-merging",
        "steps",
        "Merge started",
        "h42",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h43", "job parked", "S1-P1-merging", "landings", "Landing parked", "h42", ["conflict"]),
    (
        "h44",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Implement started",
        "h44",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h45", "task complete", "S1-P1-reviewing", "steps", "Implement closed", "h44", []),
    (
        "h46",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Review started",
        "h46",
        ["Claimed by `reviewer` on opus."],
    ),
    (
        "h47",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Implement started",
        "h47",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h48", "task complete", "S1-P1-fixing", "steps", "Implement closed", "h47", []),
    (
        "h49",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Review started",
        "h49",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h50",
        "finding add",
        "S1-P1-fixing",
        "findings",
        "Finding 1 filed, blocking",
        "h49",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h51",
        "task review",
        "S1-P1-fixing",
        "steps",
        "Review rejected",
        "h49",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h52",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Fix started",
        "h52",
        ["Claimed by `agent-f` on sonnet."],
    ),
    (
        "h53",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started",
        "h53",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h54", "task release", "S1-P1-failing", "steps", "Released", "h53", []),
    (
        "h55",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 2",
        "h55",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h56", "task release", "S1-P1-failing", "steps", "Released", "h55", []),
    (
        "h57",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 3",
        "h57",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h58", "task release", "S1-P1-failing", "steps", "Released", "h57", []),
    (
        "h59",
        "task start",
        "S1-P1-failing",
        "steps",
        "Investigate started",
        "h59",
        ["Claimed by `agent-y` on opus."],
    ),
    (
        "h60",
        "decision_add",
        "decision-D1",
        "decisions",
        "Decision raised",
        None,
        ["S1-P1-failing failed: abandon, or investigate?"],
    ),
    ("h61", "task release", "S1-P1-failing", "steps", "Released", "h59", []),
    (
        "h62",
        "task start",
        "S1-P1-owed",
        "steps",
        "Implement started",
        "h62",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h63", "task release", "S1-P1-owed", "steps", "Released", "h62", []),
    (
        "h64",
        "task start",
        "S1-P1-owed",
        "steps",
        "Implement started, round 2",
        "h64",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h65", "task release", "S1-P1-owed", "steps", "Released", "h64", []),
    (
        "h66",
        "task start",
        "S1-P1-owed",
        "steps",
        "Implement started, round 3",
        "h66",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h67", "task release", "S1-P1-owed", "steps", "Released", "h66", []),
    (
        "h68",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Implement started",
        "h68",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h69", "task release", "S1-P1-investigating", "steps", "Released", "h68", []),
    (
        "h70",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Implement started, round 2",
        "h70",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h71", "task release", "S1-P1-investigating", "steps", "Released", "h70", []),
    (
        "h72",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Implement started, round 3",
        "h72",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h73", "task release", "S1-P1-investigating", "steps", "Released", "h72", []),
    (
        "h74",
        "task start",
        "S1-P1-investigating",
        "steps",
        "Investigate started",
        "h74",
        ["Claimed by `agent-y` on opus."],
    ),
    (
        "h75",
        "task start",
        "S1-P1-queued",
        "steps",
        "Implement started",
        "h75",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h76", "task complete", "S1-P1-queued", "steps", "Implement closed", "h75", []),
    (
        "h77",
        "decision_add",
        "decision-keep",
        "decisions",
        "Decision raised",
        None,
        ["Which sources does the report keep?"],
    ),
    (
        "h78",
        "decision_add",
        "decision-date",
        "decisions",
        "Decision raised",
        None,
        ["Which date does the report show?"],
    ),
    ("h79", "decision_answer", "decision-date", "decisions", "Decision answered: end", None, []),
    (
        "h80",
        "decision_add",
        "decision-round",
        "decisions",
        "Decision raised",
        None,
        ["Should totals round?"],
    ),
    (
        "h81",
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
    ("h87", "section_set", "OLD-P-t", "edits", "Section abandonment set", None, []),
    ("a6", "rollup", "OLD-P", "steps", "Rolled up to ABANDONED", None, []),
    ("a7", "rollup", "OLD", "steps", "Rolled up to ABANDONED", None, []),
    ("a8", "task abandon", "OLD-P-t", "steps", "Abandoned", None, []),
    (
        "h91",
        "verification_run",
        "S1-P1-ready",
        "checks",
        "Verification passed",
        None,
        ["1 checks."],
    ),
    ("h92", "config set", None, "edits", "Config `lease_ttl` set", None, []),
]

ARCHIVED = {"OLD", "OLD-P", "OLD-P-t"}


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], TestClient]:
    root = tmp_path_factory.mktemp("events-seam")
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.seed(root, "full")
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

    assert by_id["h31"]["body"] == ["Totals sum the rows the sources report."]
    assert by_id["h34"]["body"] == ["The total drops the sources whose date did not change."]
    assert by_id["h50"]["body"] == ["The report omits the sources whose date did not change."]


def test_the_archived_specs_events_carry_a_ids_and_its_hot_section_rows_land_on_its_node(
    seeded: tuple[dict[str, Any], TestClient],
) -> None:
    events = window(seeded)
    cold = [e for e in events if e["id"].startswith("a")]
    sections = [e for e in events if e["cmd"] == "section_set" and e["node"] in ARCHIVED]

    assert {e["node"] for e in cold} == ARCHIVED
    assert [e["id"] for e in sections] == ["h87"]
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
