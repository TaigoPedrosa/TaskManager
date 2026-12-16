import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    git,
    make_estate,
    on_branch,
    unsynced,  # noqa: F401
)
from support.owned import job_tok
from support.schemas import without_step
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import LedgerEvent, PhasePart
from taskmanager.core.status import JobKind, JobState, Outcome, Status
from taskmanager.db.job_repo import JobRepository
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.merge.resume import FIRST_STEP, RESUME_AT

pytestmark = pytest.mark.usefixtures("unsynced")

STEP = "0005_merge_words"
PASSING = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)
runner = CliRunner()


def invoke(*args: str) -> tuple[int, str]:
    done = runner.invoke(app, list(args))
    return done.exit_code, " ".join(done.output.split())


@pytest.fixture
def parked(tmp_path: Path) -> tuple[Claims, MergeJobs, str]:
    failing = Gate(failing_pattern=r"^(FAIL \S+)$", command="exit 1", junit=None, timeout=60)
    repos = {"api": RepoConfig(push=True, gates={"main": failing})}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    landing = attach_landing(claims, False)
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    on_branch(claims.root / "api", "tm/T1", "app.py", "branch\n")
    job_id = claims.start("T1", "merger", "s1").job
    assert job_id is not None
    assert landing.run(job_id) == JobState.NEEDS_AGENT
    assert claims.start("T1", "resolver", "s2").worktree is not None
    claims.config.repos["api"] = RepoConfig(push=True, gates={"main": PASSING})
    return claims, landing, job_id


def resumed_step(
    claims: Claims, landing: MergeJobs, job_id: str, kind: JobKind, reason: str
) -> str | None:
    job = claims.jobs.get(job_id)
    assert job is not None
    job.state = JobState.NEEDS_AGENT
    job.result["reason"] = reason
    job.result["source"] = "origin/main"
    assert claims.jobs.set_state(job)
    with claims.jobs.db.get_state_connection() as conn:
        conn.execute("UPDATE jobs SET kind = ? WHERE id = ?", (kind.value, job_id))
    landing.resume(job_id, token=job_tok(landing, job_id))
    after = claims.jobs.get(job_id)
    assert after is not None
    return after.step


RESUMES_AT = {
    JobKind.MERGE: {
        **dict.fromkeys(
            [
                "unattributed",
                "no gate",
                "no tests",
                "gate timeout",
                "red",
                "parent red",
                "verify timeout",
                "target red",
            ],
            "checks",
        ),
        "push_failed": "merge",
        "error": "merge-ref",
        "no branch": "merge-ref",
    },
    JobKind.SYNC: {
        **dict.fromkeys(
            [
                "conflict",
                "unattributed",
                "no gate",
                "no tests",
                "gate timeout",
                "red",
                "parent red",
                "verify timeout",
                "target red",
            ],
            "gate",
        ),
        "push_failed": "push",
        "error": "start",
        "no branch": "start",
    },
}


@pytest.mark.parametrize("kind", [JobKind.MERGE, JobKind.SYNC])
def test_a_parked_job_of_each_kind_resumes_at_each_key_of_its_own_table(
    parked: tuple[Claims, MergeJobs, str], monkeypatch: pytest.MonkeyPatch, kind: JobKind
) -> None:
    claims, landing, job_id = parked
    monkeypatch.setattr(landing, "run", lambda _id: JobState.RUNNING)
    table = RESUME_AT[kind]
    # A resume at the first step removes the job's worktree, which the others need.
    reasons = sorted(table, key=lambda reason: table[reason] == FIRST_STEP[kind])

    landed_at = {reason: resumed_step(claims, landing, job_id, kind, reason) for reason in reasons}

    assert landed_at == RESUMES_AT[kind]


def test_the_merge_table_names_only_the_three_merge_steps_and_the_sync_table_keeps_its_own() -> (
    None
):
    assert set(RESUME_AT[JobKind.MERGE].values()) == {"merge-ref", "checks", "merge"}
    assert set(RESUME_AT[JobKind.SYNC].values()) == {"start", "gate", "push"}
    assert {k.value for k in JobKind} == {"merge", "sync", "command"}


def test_a_merge_job_runs_through_merge_ref_checks_and_merge_and_ends_in_the_ledger_as_job_merge(
    parked: tuple[Claims, MergeJobs, str],
) -> None:
    claims, landing, job_id = parked
    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.SUCCEEDED

    job = claims.jobs.get(job_id)
    assert job is not None
    assert job.kind == JobKind.MERGE
    assert [p.step for p in job.phases] == ["merge-ref", "checks", "checks", "merge"]
    subject = git(claims.root / "api", "log", "-1", "--format=%s", "origin/main")
    assert subject == "merge(T1): merge tm/T1 into main"
    commands = [e.command for e in claims.ops.ledger_repo.list_events(target_id="T1")]
    assert "job merge" in commands and "job land" not in commands


def test_the_start_command_is_merge_start_and_land_start_gets_the_parsers_error(
    tmp_path: Path,
) -> None:
    code, output = invoke("merge", "start", "--help")
    assert code == 0 and "merge of a node" in output

    code, output = invoke("land", "start", "T1")
    assert code == 2
    assert "No such command" in output


def stored_before_the_step(db_file: Path) -> None:
    """One merge job at each old step, a sync job and a job with recorded phases, in the shape
    the step reads: kind `land`, the old step names and parts."""
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, STEP)
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status) VALUES ('T', 'task', 'T', 'READY')"
        )
        phases = [
            {
                "step": "start",
                "started_at": "2026-12-01T10:00:00+00:00",
                "ended_at": "2026-12-01T10:00:05+00:00",
                "outcome": "gate",
                "parts": [],
            },
            {
                "step": "push",
                "started_at": "2026-12-01T10:00:05+00:00",
                "ended_at": None,
                "outcome": None,
                "parts": [
                    {"name": "after_land", "started_at": "2026-12-01T10:00:06+00:00"},
                    {"name": "push", "started_at": "2026-12-01T10:00:07+00:00"},
                ],
            },
        ]
        rows = [
            ("land-start", "land", "start", "[]"),
            ("land-gate", "land", "gate", "[]"),
            ("land-push", "land", "push", json.dumps(phases)),
            ("land-verify", "land", "verify", "[]"),
            ("sync-gate", "sync", "gate", "[]"),
        ]
        for job_id, kind, step, phases_json in rows:
            conn.execute(
                "INSERT INTO jobs (id, kind, node_id, repo, target, state, step, heartbeat, "
                "phases_json) VALUES (?, ?, 'T', 'api', 'main', 'needs_agent', ?, "
                "'2026-12-01 10:00:00', ?)",
                (job_id, kind, step, phases_json),
            )
        conn.commit()


def test_the_migration_renames_a_land_jobs_kind_steps_and_recorded_phases_and_keeps_a_sync_job(
    estate: Path,
) -> None:
    db_file = estate / ".taskmanager" / "state.db"
    stored_before_the_step(db_file)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    with closing(sqlite3.connect(db_file)) as conn:
        read = {
            job_id: (kind, step)
            for job_id, kind, step in conn.execute("SELECT id, kind, step FROM jobs")
        }
        assert read == {
            "land-start": ("merge", "merge-ref"),
            "land-gate": ("merge", "checks"),
            "land-push": ("merge", "merge"),
            "land-verify": ("merge", "merge"),
            "sync-gate": ("sync", "gate"),
        }
        (raw,) = conn.execute("SELECT phases_json FROM jobs WHERE id = 'land-push'").fetchone()
        phases = json.loads(raw)
        assert [p["step"] for p in phases] == ["merge-ref", "merge"]
        assert [q["name"] for q in phases[1]["parts"]] == ["after_merge", "push"]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE jobs SET kind = 'land' WHERE id = 'land-gate'")
        index = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_jobs_node'"
        ).fetchone()
        assert index is not None
    repository = JobRepository(_manager(estate))
    migrated = repository.get("land-push")
    assert migrated is not None
    assert [(p.step, [q.name for q in p.parts]) for p in migrated.phases] == [
        ("merge-ref", []),
        ("merge", ["after_merge", "push"]),
    ]


def _manager(estate: Path):  # type: ignore[no-untyped-def]
    from support.closing import closed_with_test

    from taskmanager.db.connection import DatabaseManager

    return closed_with_test(DatabaseManager(estate / ".taskmanager"))


def test_restoring_an_export_at_the_previous_format_maps_the_same_job_rows(
    tmp_path: Path,
) -> None:
    from taskmanager.renderers.importers.jobs import landings_with_merge_words

    exported = [
        {
            "phases": [
                {"step": "start", "parts": []},
                {"step": "gate", "parts": []},
                {"step": "push", "parts": [{"name": "after_land"}]},
                {"step": "verify", "parts": [{"name": "verify"}]},
            ]
        }
    ]

    landings_with_merge_words(exported)

    assert [p["step"] for p in exported[0]["phases"]] == ["merge-ref", "checks", "merge", "merge"]
    assert exported[0]["phases"][2]["parts"] == [{"name": "after_merge"}]
    assert exported[0]["phases"][3]["parts"] == [{"name": "verify"}]
    PhasePart.model_validate({"name": "after_merge", "started_at": datetime.now(tz=UTC)})
    with pytest.raises(ValueError, match="after_land"):
        PhasePart.model_validate({"name": "after_land", "started_at": datetime.now(tz=UTC)})


def ledger_row(row_id: int, command: str, payload: dict[str, object]) -> LedgerEvent:
    return LedgerEvent(
        id=row_id,
        actor_id="a",
        command=command,
        target_id="T",
        payload=payload,
        timestamp=datetime(2026, 12, 1, 10, row_id, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    "subject", ["merge(T1): merge tm/T1 into main", "merge(T1): land tm/T1 on main"]
)
def test_an_earlier_merge_of_the_branch_is_found_by_the_subject_of_either_wording(
    parked: tuple[Claims, MergeJobs, str], tmp_path: Path, subject: str
) -> None:
    claims, landing, job_id = parked
    job = claims.jobs.get(job_id)
    assert job is not None
    repo = tmp_path / "history"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        subject,
    )

    assert gitops.has_commit_titled(repo, "main", *landing._merged_titles(job))
    assert not gitops.has_commit_titled(repo, "main", "merge(T2): merge tm/T2 into ")


def test_a_resumed_build_forgets_that_an_earlier_build_found_the_branch_on_the_target(
    parked: tuple[Claims, MergeJobs, str],
) -> None:
    claims, landing, job_id = parked
    job = claims.jobs.get(job_id)
    assert job is not None
    job.state = JobState.NEEDS_AGENT
    job.result.update({"reason": "error", "source": "origin/main", "already_landed": True})
    assert claims.jobs.set_state(job)

    landing.resume(job_id, token=job_tok(landing, job_id))

    after = claims.jobs.get(job_id)
    assert after is not None
    assert "already_landed" not in after.result
