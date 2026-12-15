"""A landing job written through `JobRepository` reaches a live session, and each live failure
answers as the contract lists. The `live` fixture is `test_web_ws_seam.py`'s."""

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from support.closing import closed_with_test

from integration import test_web_ws_seam as seam
from taskmanager.core.models import Job, JobPhase
from taskmanager.core.status import JobKind
from taskmanager.db.job_repo import JobRepository
from taskmanager.di.container import create_container
from taskmanager.web import estate, ui
from taskmanager.web.live import BUILD_RETRY

Live = seam.Live
live = seam.live
seeded_estate = seam.seeded_estate
START = datetime(2026, 1, 1, tzinfo=UTC)


def land_job(ident: str = "land-1") -> Job:
    return Job(
        id=ident,
        kind=JobKind.LAND,
        node_id="S1-P1-a",
        repo="core",
        target="main",
        started_at=START,
        phases=[JobPhase(step="start", started_at=START)],
    )


def jobs_of(live: Live) -> JobRepository:
    return closed_with_test(create_container(live.root)).get(JobRepository)


def grow(jobs: JobRepository, ident: str, step: str) -> None:
    job = jobs.get(ident)
    assert job is not None
    job.phases[-1].ended_at = START + timedelta(seconds=len(job.phases))
    job.phases.append(JobPhase(step=step, started_at=START + timedelta(seconds=len(job.phases))))
    assert jobs.set_state(job)


def test_a_new_phase_written_to_a_land_job_reaches_the_session_as_one_landing_op(
    live: Live,
) -> None:
    jobs = jobs_of(live)
    jobs.create(land_job())
    live.settle()
    live.subscribe(reset=True)

    grow(jobs, "land-1", "gate")
    items = live.build()

    landings = [i for i in items if i["op"] == "landing"]
    assert len(landings) == 1
    assert landings[0]["landing"]["id"] == "land-1"
    assert [p["step"] for p in landings[0]["landing"]["phases"]] == ["start", "gate"]


def test_a_landings_read_that_fails_once_sends_nothing_then_the_landing_op(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = jobs_of(live)
    jobs.create(land_job())
    live.settle()
    live.subscribe(reset=True)
    real = estate._landings
    calls: list[int] = []

    def fails_once(store: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("jobs are unreadable")
        return real(store)

    monkeypatch.setattr(estate, "_landings", fails_once)
    grow(jobs, "land-1", "gate")
    assert live.client.portal is not None

    live.client.portal.call(live._refresh, live.hub)
    assert len(live.failures) == 1
    live.failures.clear()
    quiet = live.subscribe()
    assert quiet["type"] == "update"
    assert quiet["re"] == live.n
    assert quiet["items"] == []

    now = live.hub._clock()
    monkeypatch.setattr(live.hub, "_clock", lambda: now + BUILD_RETRY + timedelta(seconds=1))
    items = live.build()
    assert [i["landing"]["id"] for i in items if i["op"] == "landing"] == ["land-1"]


def test_a_subscribe_whose_body_read_fails_gets_an_error_frame(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_of(live).create(land_job())

    def unreadable(*_: Any) -> Any:
        raise ValueError("phases_json does not parse")

    monkeypatch.setattr("taskmanager.web.bodies.bulk_jobs", unreadable)

    frame = live.subscribe(reset=True, watch=["S1-P1-a"])

    assert frame == {
        "type": "error",
        "re": live.n,
        "detail": "the server failed to answer the subscribe",
        "bundle": ui.bundle_hash(),
    }


def test_every_frame_carries_the_bundle_the_page_was_served_with(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = live.client.get("/")
    match = re.search(r'window\.BUNDLE = "([0-9a-f]+)"', page.text)
    assert match is not None
    served = match.group(1)
    assert page.headers["cache-control"] == "no-store"
    jobs = jobs_of(live)
    jobs.create(land_job())

    snapshot = live.subscribe(reset=True)
    grow(jobs, "land-1", "gate")
    live.settle()
    update = live.ws.receive_json()
    live.ws.send_json({"type": "nonsense", "id": 99})
    error = live.ws.receive_json()

    assert (snapshot["type"], update["type"], error["type"]) == ("snapshot", "update", "error")
    assert {snapshot["bundle"], update["bundle"], error["bundle"]} == {served}

    monkeypatch.setattr(ui, "bundle_hash", lambda: "another-build")
    resubscribed = live.subscribe(reset=True)
    live.ws.send_json({"type": "nonsense", "id": 100})
    refused = live.ws.receive_json()
    assert {resubscribed["bundle"], refused["bundle"]} == {"another-build"}
    assert "another-build" != served
