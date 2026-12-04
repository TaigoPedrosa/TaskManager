from pathlib import Path

from test_gate_attribution import PATTERN, claimed, configured, open_estate

from taskmanager.core.models import LedgerEvent
from taskmanager.core.status import JobState
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate
from taskmanager.engine.landing import Landing


def events(claims: Claims, command: str) -> list[LedgerEvent]:
    return [e for e in claims.ops.ledger_repo.list_events("T1", 500) if e.command == command]


def test_a_landing_parks_once_and_each_resume_that_stops_again_records_it_stopped_again(
    estate: Path,
) -> None:
    claims = open_estate(estate, Gate(command="true", failing_pattern=PATTERN))
    _, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    ungated = Landing(
        estate, configured(None), claims, CacheRepository(claims.nodes.db), claims.jobs, False
    )

    assert ungated.run(job_id) == JobState.NEEDS_AGENT
    assert [(e.target_id, e.payload) for e in events(claims, "job parked")] == [
        ("T1", {"job": job_id, "reason": "no gate"})
    ]
    claims.start("T1", "agent", "s1")
    assert ungated.resume(job_id) == JobState.NEEDS_AGENT
    assert len(events(claims, "job parked")) == 1
    assert len(events(claims, "job stopped again")) == 1
