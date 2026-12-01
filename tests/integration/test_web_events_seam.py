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
# The body of h35 is the fix's commit, which only the seeded repository knows.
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
        "verification_add",
        "S1-P1-ready",
        "edits",
        "Verification added",
        None,
        ["file_exists `shared.txt`"],
    ),
    (
        "h20",
        "condition_add",
        "S1-P1-blocked",
        "edits",
        "Condition 1 added",
        None,
        ["the release freeze lifts"],
    ),
    ("h21", "attach", "S1-P1-ready", "edits", "Attached `75cb4bf066221fd3.txt`", None, []),
    (
        "h22",
        "task start",
        "S1-P1-held",
        "steps",
        "Implement started",
        "h22",
        ["Claimed by `agent-held` on sonnet."],
    ),
    (
        "h23",
        "task start",
        "S1-P1-implementing",
        "steps",
        "Implement started",
        "h23",
        ["Claimed by `agent-i` on sonnet."],
    ),
    (
        "h24",
        "task start",
        "S1-P1-merging",
        "steps",
        "Implement started",
        "h24",
        ["Claimed by `agent-m` on sonnet."],
    ),
    ("h25", "task complete", "S1-P1-merging", "steps", "Implement closed", "h24", []),
    (
        "h26",
        "task start",
        "S1-P1-merging",
        "steps",
        "Review started",
        "h26",
        ["Claimed by `reviewer` on sonnet."],
    ),
    ("h27", "task review", "S1-P1-merging", "steps", "Review approved", "h26", []),
    (
        "h28",
        "task start",
        "S1-P1-landed",
        "steps",
        "Implement started",
        "h28",
        ["Claimed by `agent-a` on sonnet."],
    ),
    (
        "h29",
        "note add",
        "S1-P1-landed",
        "notes",
        "Note 1 added",
        "h28",
        ["Totals sum the rows the sources report."],
    ),
    ("h30", "task complete", "S1-P1-landed", "steps", "Implement closed", "h28", []),
    (
        "h31",
        "task start",
        "S1-P1-landed",
        "steps",
        "Review started",
        "h31",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h32",
        "finding add",
        "S1-P1-landed",
        "findings",
        "Finding 1 filed, blocking",
        "h31",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h33",
        "task review",
        "S1-P1-landed",
        "steps",
        "Review rejected",
        "h31",
        ["The total drops the sources whose date did not change."],
    ),
    (
        "h34",
        "task start",
        "S1-P1-landed",
        "steps",
        "Fix started",
        "h34",
        ["Claimed by `agent-b` on sonnet."],
    ),
    (
        "h35",
        "finding closed",
        "S1-P1-landed",
        "findings",
        "Finding 1 closed",
        "h34",
        CLOSING_COMMIT,
    ),
    ("h36", "task complete", "S1-P1-landed", "steps", "Fix closed", "h34", []),
    (
        "h37",
        "task start",
        "S1-P1-landed",
        "steps",
        "Merge started",
        "h37",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h38", "section_set", "S1-P1-landed", "edits", "Section merge set", "h37", []),
    ("h39", "job land", "S1-P1-landed", "landings", "Landed", "h37", []),
    (
        "h40",
        "task start",
        "S1-P1-merging",
        "steps",
        "Merge started",
        "h40",
        ["Claimed by `merger` on sonnet."],
    ),
    ("h41", "job parked", "S1-P1-merging", "landings", "Landing parked", "h40", ["conflict"]),
    (
        "h42",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Implement started",
        "h42",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h43", "task complete", "S1-P1-reviewing", "steps", "Implement closed", "h42", []),
    (
        "h44",
        "task start",
        "S1-P1-reviewing",
        "steps",
        "Review started",
        "h44",
        ["Claimed by `reviewer` on opus."],
    ),
    (
        "h45",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Implement started",
        "h45",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h46", "task complete", "S1-P1-fixing", "steps", "Implement closed", "h45", []),
    (
        "h47",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Review started",
        "h47",
        ["Claimed by `reviewer` on sonnet."],
    ),
    (
        "h48",
        "finding add",
        "S1-P1-fixing",
        "findings",
        "Finding 1 filed, blocking",
        "h47",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h49",
        "task review",
        "S1-P1-fixing",
        "steps",
        "Review rejected",
        "h47",
        ["The report omits the sources whose date did not change."],
    ),
    (
        "h50",
        "task start",
        "S1-P1-fixing",
        "steps",
        "Fix started",
        "h50",
        ["Claimed by `agent-f` on sonnet."],
    ),
    (
        "h51",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started",
        "h51",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h52", "task release", "S1-P1-failing", "steps", "Released", "h51", []),
    (
        "h53",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 2",
        "h53",
        ["Claimed by `agent-x` on sonnet."],
    ),
    ("h54", "task release", "S1-P1-failing", "steps", "Released", "h53", []),
    (
        "h55",
        "task start",
        "S1-P1-failing",
        "steps",
        "Implement started, round 3",
        "h55",
        ["Claimed by `agent-x` on sonnet."],
    ),
    (
        "h56",
        "decision_add",
        "decision-D1",
        "decisions",
        "Decision raised",
        None,
        ["S1-P1-failing failed: abandon, or investigate?"],
    ),
    ("h57", "task release", "S1-P1-failing", "steps", "Released", "h55", []),
    (
        "h58",
        "task start",
        "S1-P1-queued",
        "steps",
        "Implement started",
        "h58",
        ["Claimed by `agent` on sonnet."],
    ),
    ("h59", "task complete", "S1-P1-queued", "steps", "Implement closed", "h58", []),
    (
        "h60",
        "decision_add",
        "decision-keep",
        "decisions",
        "Decision raised",
        None,
        ["Which sources does the report keep?"],
    ),
    (
        "h61",
        "decision_add",
        "decision-date",
        "decisions",
        "Decision raised",
        None,
        ["Which date does the report show?"],
    ),
    ("h62", "decision_answer", "decision-date", "decisions", "Decision answered: end", None, []),
    (
        "h63",
        "decision_add",
        "decision-round",
        "decisions",
        "Decision raised",
        None,
        ["Should totals round?"],
    ),
    (
        "h64",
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
    ("h70", "section_set", "OLD-P-t", "edits", "Section abandonment set", None, []),
    ("a6", "rollup", "OLD-P", "steps", "Rolled up to ABANDONED", None, []),
    ("a7", "rollup", "OLD", "steps", "Rolled up to ABANDONED", None, []),
    ("a8", "task abandon", "OLD-P-t", "steps", "Abandoned", None, []),
    (
        "h74",
        "verification_run",
        "S1-P1-ready",
        "checks",
        "Verification passed",
        None,
        ["1 checks."],
    ),
    ("h75", "config set", None, "edits", "Config `lease_ttl` set", None, []),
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

    assert by_id["h29"]["body"] == ["Totals sum the rows the sources report."]
    assert by_id["h32"]["body"] == ["The total drops the sources whose date did not change."]
    assert by_id["h48"]["body"] == ["The report omits the sources whose date did not change."]


def test_the_archived_specs_events_carry_a_ids_and_its_hot_section_rows_land_on_its_node(
    seeded: tuple[dict[str, Any], TestClient],
) -> None:
    events = window(seeded)
    cold = [e for e in events if e["id"].startswith("a")]
    sections = [e for e in events if e["cmd"] == "section_set" and e["node"] in ARCHIVED]

    assert {e["node"] for e in cold} == ARCHIVED
    assert [e["id"] for e in sections] == ["h70"]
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
