import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from support.closing import closed_with_test

from integration.flow_estate import initialised
from integration.test_web_estate_seam import build
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import Job, JobPhase, PhasePart
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.operations import Operations
from taskmanager.web.app import create_app
from taskmanager.web.live import _diff, _Index
from taskmanager.web.ui import bundle_hash, get_web_html

START = datetime(2026, 1, 1, tzinfo=UTC)
NOW = START + timedelta(days=1)
FIXTURE = Path(__file__).parents[1] / "web" / "fixtures" / "landing.json"


def landing(ident: str, hours: int, state: JobState = JobState.SUCCEEDED) -> Job:
    start = START + timedelta(hours=hours)
    return Job(
        id=ident,
        kind=JobKind.LAND,
        node_id="S-P-T",
        repo="core",
        target="main",
        state=state,
        started_at=start,
        ended_at=start + timedelta(minutes=2),
        phases=[
            JobPhase(
                step="gate",
                started_at=start,
                ended_at=start + timedelta(minutes=2),
                outcome=state.value,
                parts=[PhasePart(name="gate_tip", started_at=start, seconds=90.0, ok=True)],
            )
        ],
    )


def seeded(root: Path) -> str:
    initialised(root)
    container = closed_with_test(create_container(root))
    ops = container.get(Operations)
    spec = ops.add_spec("S", slug="S")
    plan = ops.add_plan("P", spec, slug="P")
    ops.add_task("T", plan, slug="T")
    ver = ops.add_verification("S-P-T", VerificationType.TEST_COMMAND, "uv run pytest")
    jobs = container.get(JobRepository)
    jobs.create(landing("land-late", 5))
    jobs.create(landing("land-early", 1, JobState.OWN_DEFECT))
    jobs.create(
        Job(id="land-unstarted", kind=JobKind.LAND, node_id="S-P-T", repo="core", target="main")
    )
    jobs.create(Job(id="sync-1", kind=JobKind.SYNC, node_id="S-P-T", repo="core", target="main"))
    container.get(NodeRepository).add_verification_results(
        [
            VerificationRecord(
                node_id="S-P-T",
                row_key=key,
                commit_sha="abc",
                on_own_branch=True,
                passed=passed,
                timed_out=False,
                ran_at=START,
                ran_by="land-late",
                started_at=None if seconds is None else START,
                seconds=seconds,
            )
            for key, passed, seconds in ((ver.row_key, True, 12.5), ("gone-key", False, None))
        ]
    )
    return ver.row_key


def test_the_estate_lists_each_started_landing_with_its_rows_oldest_first(tmp_path: Path) -> None:
    row_key = seeded(tmp_path)
    landings = build(tmp_path, NOW)["landings"]
    assert [x["id"] for x in landings] == ["land-early", "land-late"]
    late = landings[1]
    assert {k: late[k] for k in ("node", "repo", "target", "state")} == {
        "node": "S-P-T",
        "repo": "core",
        "target": "main",
        "state": "succeeded",
    }
    assert late["started_at"] == "2026-01-01T05:00:00Z"
    assert late["phases"][0]["parts"][0]["name"] == "gate_tip"
    assert late["rows"] == [
        {
            "node": "S-P-T",
            "row_key": row_key,
            "label": "test_command uv run pytest",
            "started_at": "2026-01-01T00:00:00Z",
            "seconds": 12.5,
            "passed": True,
            "timed_out": False,
        },
        {
            "node": "S-P-T",
            "row_key": "gone-key",
            "label": "",
            "started_at": None,
            "seconds": None,
            "passed": False,
            "timed_out": False,
        },
    ]
    assert landings[0]["rows"] == []


def test_the_estate_hash_moves_when_a_landing_phase_closes(tmp_path: Path) -> None:
    seeded(tmp_path)
    before = build(tmp_path, NOW)["meta"]["hash"]
    jobs = closed_with_test(create_container(tmp_path)).get(JobRepository)
    job = jobs.get("land-late")
    assert job is not None
    job.phases[0].parts[0].seconds = 91.0
    assert jobs.set_state(job)
    assert build(tmp_path, NOW)["meta"]["hash"] != before


def test_the_landing_fixture_has_the_shape_an_estate_entry_has(tmp_path: Path) -> None:
    seeded(tmp_path)
    entry = build(tmp_path, NOW)["landings"][1]
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert set(fixture["landing"]) == set(entry)
    assert set(fixture["landing"]["rows"][0]) == set(entry["rows"][0])
    assert fixture["job"]["id"] == fixture["landing"]["id"]
    names = {p["name"] for ph in fixture["landing"]["phases"] for p in ph["parts"]}
    assert {"gate_tip", "gate_base", "lock_wait", "verify"} <= names


def test_the_page_names_its_build_and_is_never_cached(tmp_path: Path) -> None:
    seeded(tmp_path)
    with TestClient(create_app(tmp_path)) as client:
        page = client.get("/now")
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "subscribe", "id": 1, "reset": True, "watch": [], "windows": {}})
            snapshot = ws.receive_json()
            ws.send_json({"type": "subscribe", "id": 2, "reset": False, "watch": [], "windows": {}})
            update = ws.receive_json()
            ws.send_json({"type": "nope"})
            error = ws.receive_json()
    assert page.headers["cache-control"] == "no-store"
    assert f"window.BUNDLE = {json.dumps(bundle_hash())};" in page.text
    assert len(bundle_hash()) == 64
    assert [f["type"] for f in (snapshot, update, error)] == ["snapshot", "update", "error"]
    assert {f["bundle"] for f in (snapshot, update, error)} == {bundle_hash()}
    assert [x["id"] for x in snapshot["estate"]["landings"]] == ["land-early", "land-late"]


def test_the_static_export_names_its_build() -> None:
    assert f"window.BUNDLE = {json.dumps(bundle_hash())};" in get_web_html("x", {"nodes": {}})


def test_a_changed_landing_is_one_landing_op_and_a_removed_one_a_drop() -> None:
    def index(*landings: dict[str, Any]) -> _Index:
        return _Index({}, {}, {}, {x["id"]: x for x in landings}, {})

    a = {"id": "land-a", "state": "running"}
    b = {"id": "land-b", "state": "running"}
    items = _diff(index(a, b), index({**a, "state": "succeeded"}), {})
    assert items == [
        {"op": "landing", "landing": {"id": "land-a", "state": "succeeded"}},
        {"op": "drop", "kind": "landing", "id": "land-b"},
    ]
