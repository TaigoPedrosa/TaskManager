"""How many tests a gate run ran, read on every run that finished, red or green, and a run killed
at its timeout read as no verdict: what a landing and a sync do with each."""

import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import attach_landing, unsynced  # noqa: F401
from support.repos import git
from test_gate_attribution import PATTERN, Control, land, open_estate
from test_gate_attribution import control as hangs  # noqa: F401
from test_landing_robustness import baseline_job, cache_of
from test_sync_landing import TRUE, lagging_parent

from taskmanager.core.status import Action, JobState
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import gates
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.gates import GateRun
from taskmanager.engine.merge import MergeJobs

COUNT = r"(\d+) passed"
CASE = '<testcase classname="tests.test_a" file="tests/test_a.py" name="{name}">{body}</testcase>'
ONE = "tests/test_a.py::test_one"


def report(*cases: tuple[str, str]) -> str:
    return "<testsuite>" + "".join(CASE.format(name=n, body=b) for n, b in cases) + "</testsuite>"


RAN = report(("test_one", ""))
FAILED = report(("test_one", "<failure/>"))
SKIPPED = report(("test_one", "<skipped/>"))
EMPTY = "<testsuite/>"

# Copies the committed junit.xml as its report and exits with exit.txt; `--hang` in the command
# is what the `hangs` fixture times out.
REPORTED = Gate(
    command='mkdir -p .gate && cp junit.xml .gate/report.xml; exit "$(cat exit.txt)" # --hang',
    junit=".gate/*.xml",
    failing_pattern=PATTERN,
    timeout=60,
)
BASE = {"junit.xml": RAN, "exit.txt": "0\n"}


def hanging(request: pytest.FixtureRequest) -> Control:
    """The gate attribution tests' `control`, imported here as `hangs`."""
    found: Control = request.getfixturevalue("hangs")
    return found


def writes(text: str, exit_code: int = 0) -> str:
    return f"printf '%s' '{text}' > report.xml; exit {exit_code}"


@pytest.mark.parametrize(
    ("command", "junit", "tests_ran", "counted"),
    [
        (writes(RAN, 1), "report.xml", None, (1, None, 1)),
        ("exit 1", "out/*.xml", None, (1, "no test report matches out/*.xml", 0)),
        (
            writes("<testsuite", 1),
            "report.xml",
            None,
            (1, "test report report.xml could not be read", 0),
        ),
        ("echo 3 passed; exit 1", None, COUNT, (1, None, 3)),
        (
            "echo 0 passed; exit 1",
            None,
            COUNT,
            (1, f"the gate ran 0 tests (tests_ran {COUNT!r})", 0),
        ),
        (f"echo 5 passed; {writes(RAN)}", "report.xml", COUNT, (0, None, 1)),
        ("exit 1", None, None, (1, None, None)),
    ],
    ids=[
        "red-report",
        "red-no-report",
        "red-unreadable",
        "red-count",
        "red-zero",
        "report-wins",
        "uncounted",
    ],
)
def test_a_finished_run_counts_its_tests_red_or_green(
    tmp_path: Path,
    command: str,
    junit: str | None,
    tests_ran: str | None,
    counted: tuple[int, str | None, int | None],
) -> None:
    run = gates.run_gate(command, tmp_path, 10, junit, tests_ran)

    assert (run.exit_code, run.no_tests, run.tests_ran) == counted


def test_a_report_whose_cases_are_all_skipped_ran_no_test(tmp_path: Path) -> None:
    both = report(("test_one", "<skipped/>"), ("test_two", '<skipped message="later"/>'))

    run = gates.run_gate(writes(both), tmp_path, 10, "report.xml")

    assert (run.no_tests, run.tests_ran, run.cases) == (
        "test report report.xml holds 2 tests, every one skipped",
        0,
        (),
    )


def test_a_skipped_case_neither_counts_passes_nor_fails(tmp_path: Path) -> None:
    mixed = report(("test_one", "<skipped/>"), ("test_two", ""))

    run = gates.run_gate(writes(mixed, 1), tmp_path, 10, "report.xml")

    assert (run.tests_ran, [c.id for c in run.cases]) == (1, ["tests/test_a.py::test_two"])
    assert gates.outcomes(run, [ONE, "tests/test_a.py::test_two"]) == {
        "tests/test_a.py::test_two": False
    }


def test_a_red_rerun_whose_every_case_was_skipped_could_not_run(tmp_path: Path) -> None:
    run = gates.run_gate(writes(SKIPPED, 1), tmp_path, 10, "report.xml")

    assert gates.could_not_run(run)


def test_a_run_killed_at_its_timeout_counts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Expiring(subprocess.Popen[str]):
        def communicate(self, input: Any = None, timeout: float | None = None) -> Any:
            if timeout is not None:
                raise subprocess.TimeoutExpired(self.args, timeout)
            return super().communicate(input)

    monkeypatch.setattr(subprocess, "Popen", Expiring)

    run = gates.run_gate(writes(RAN), tmp_path, 7, "report.xml", COUNT)

    assert (run.timed_out, run.no_tests, run.tests_ran) == (True, None, None)


@pytest.mark.parametrize(
    ("keys", "counts"),
    [
        ({"junit": "r.xml"}, True),
        ({"tests_ran": COUNT}, True),
        ({"failing_pattern": PATTERN}, False),
    ],
)
def test_a_gate_counts_tests_when_it_declares_a_report_or_a_count(
    keys: dict[str, Any], counts: bool
) -> None:
    assert gates.counts_tests(Gate(command="make test", **keys)) is counts


@pytest.mark.parametrize(
    ("tests_ran", "no_tests"),
    [(3, None), (0, "its stored run counted 0 tests"), (None, None)],
)
def test_a_stored_baseline_keeps_its_count(
    memory_estate: DatabaseManager, tests_ran: int | None, no_tests: str | None
) -> None:
    cache = CacheRepository(memory_estate)

    cache.put_baseline("api", "abc", "h", GateRun(1, frozenset({ONE}), "tail", tests_ran=tests_ran))

    assert cache.get_baseline("api", "abc", "h") == GateRun(
        1, frozenset({ONE}), "tail", no_tests, tests_ran=tests_ran
    )


def test_a_cache_made_before_baselines_kept_a_count_gains_it_and_its_rows_read_unknown(
    memory_estate: DatabaseManager,
) -> None:
    with memory_estate.get_cache_connection() as conn:
        conn.execute("DROP TABLE gate_baselines")
        conn.execute(
            "CREATE TABLE gate_baselines (repo TEXT NOT NULL, target_sha TEXT NOT NULL, "
            "template_hash TEXT NOT NULL, exit_code INTEGER NOT NULL, failing_json TEXT, "
            "tail TEXT NOT NULL, created_at TIMESTAMP NOT NULL, "
            "PRIMARY KEY (repo, target_sha, template_hash))"
        )
        conn.execute(
            "INSERT INTO gate_baselines VALUES ('api', 'old', 'h', 0, '[]', 'green', "
            "'2026-01-01 00:00:00')"
        )
        conn.commit()
    cache = CacheRepository(memory_estate)

    old = cache.get_baseline("api", "old", "h")
    cache.put_baseline("api", "new", "h", GateRun(0, frozenset(), "green", tests_ran=4))

    assert old == GateRun(0, frozenset(), "green")
    new = cache.get_baseline("api", "new", "h")
    assert new is not None and new.tests_ran == 4
    db = sqlite3.connect(memory_estate.cache_db)
    columns = [row[1] for row in db.execute("PRAGMA table_info(gate_baselines)")]
    db.close()
    assert columns[-1] == "tests_ran"


@pytest.mark.parametrize(
    ("gate", "runs_again"),
    [(REPORTED, True), (Gate(command="true", failing_pattern=PATTERN, timeout=60), False)],
    ids=["counting", "uncounted"],
)
def test_a_stored_base_with_no_count_runs_again_where_the_gate_counts_tests(
    estate: Path, monkeypatch: pytest.MonkeyPatch, gate: Gate, runs_again: bool
) -> None:
    claims = open_estate(estate, gate)
    landing = MergeJobs(claims.root, claims.config, claims, cache_of(claims), claims.jobs, False)
    fresh = GateRun(1, frozenset({ONE}), "fresh", tests_ran=2)
    monkeypatch.setattr(landing, "_run_gate", lambda *_args, **_kwargs: fresh)
    job = baseline_job(claims)
    sha, key = str(job.result["base_sha"]), gates.template_hash(gate)
    stale = GateRun(0, frozenset(), "stale")
    landing.cache.put_baseline("api", sha, key, stale)

    assert landing._baseline(job, gate) == (fresh if runs_again else stale)

    stored = landing.cache.get_baseline("api", sha, key)
    assert stored is not None and stored.tests_ran == (2 if runs_again else None)


@pytest.mark.parametrize("exit_code", ["0", "1"], ids=["green", "red"])
def test_a_tip_that_ran_no_test_where_the_base_ran_tests_is_an_own_defect(
    estate: Path, exit_code: str
) -> None:
    claims = open_estate(estate, REPORTED, BASE)

    job, state = land(claims, "T1", {"junit.xml": SKIPPED, "exit.txt": f"{exit_code}\n"})

    assert state == JobState.OWN_DEFECT
    assert str(job.result["finding"]).startswith(
        "the gate ran no test at the tip (test report .gate/report.xml holds 1 tests, every one "
        f"skipped), where main at {str(job.result['base_sha'])[:12]} ran 1 tests"
    )


def test_a_tip_and_a_base_that_both_ran_no_test_stop_on_no_tests_naming_both(
    estate: Path,
) -> None:
    claims = open_estate(estate, REPORTED, {"junit.xml": SKIPPED, "exit.txt": "0\n"})

    job, state = land(claims, "T1", {"junit.xml": EMPTY})

    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "no tests")
    sha = str(job.result["base_sha"])[:12]
    assert str(job.result["detail"]).startswith(
        "the gate ran no test (at the tip, test report .gate/report.xml holds 0 tests; at main "
        f"{sha}, test report .gate/report.xml holds 1 tests, every one skipped): a gate that ran "
        "no tests is no verdict, red or green"
    )
    assert {"tip", "base"} <= set(job.result)


def test_a_red_tip_whose_base_ran_no_test_stops_on_no_tests_naming_the_base(
    estate: Path,
) -> None:
    claims = open_estate(estate, REPORTED, {"junit.xml": SKIPPED, "exit.txt": "0\n"})

    job, state = land(claims, "T1", {"junit.xml": FAILED, "exit.txt": "1\n"})

    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "no tests")
    sha = str(job.result["base_sha"])[:12]
    assert str(job.result["detail"]).startswith(
        f"the gate ran no test (at main {sha}, test report .gate/report.xml holds 1 tests, every "
        "one skipped)"
    )
    assert "tip" not in job.result and "base" in job.result


@pytest.mark.parametrize(
    "branch",
    [{"junit.xml": SKIPPED}, {"junit.xml": FAILED, "exit.txt": "1\n"}],
    ids=["tip-ran-none", "tip-red"],
)
def test_a_base_run_past_its_timeout_stops_on_the_gate_timeout(
    estate: Path, request: pytest.FixtureRequest, branch: dict[str, str]
) -> None:
    timer = hanging(request)
    timer.hang = "base"
    claims = open_estate(estate, REPORTED, BASE)

    job, state = land(claims, "T1", branch)

    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "gate timeout")
    assert str(job.result["detail"]).startswith("the base run ran past 60 s")
    assert str(job.result["base"]).endswith("timed out after 60s")


def test_a_resumed_gate_timeout_runs_the_gate_again(
    estate: Path, request: pytest.FixtureRequest
) -> None:
    timer = hanging(request)
    timer.hang = "tip"
    claims = open_estate(estate, REPORTED, BASE)
    job, state = land(claims, "T1", {"other.txt": "x\n"})
    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "gate timeout")
    resolver = claims.start("T1", "resolver", "s2")
    assert resolver.action == Action.MERGE
    timer.hang = None

    assert (
        attach_landing(claims).resume(job.id, agent="resolver", token=resolver.token)
        == JobState.SUCCEEDED
    )

    resumed = claims.jobs.get(job.id)
    assert resumed is not None
    assert resumed.result["resumed_from"]["reason"] == "gate timeout"
    assert [t.split(":")[0] for t in resumed.result["gate_times"]] == ["gate tip", "gate tip"]
    assert git(claims.root / "api", "show", "origin/main:other.txt") == "x"


def synced(tmp_path: Path, parent: Gate) -> tuple[Any, MergeJobs, str]:
    repos = {"api": RepoConfig(push=True, gates={"main": TRUE, "parent": parent})}
    claims, landing = lagging_parent(tmp_path, ProjectConfig(repos=repos))
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None
    return claims, landing, first.job


@pytest.mark.usefixtures("unsynced")
def test_a_sync_whose_parent_gate_runs_past_its_timeout_stops_on_the_gate_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, job_id = synced(tmp_path, TRUE)
    killed = GateRun(gates.TIMEOUT_EXIT, None, "out\ntimed out after 60s", timed_out=True)
    monkeypatch.setattr(landing, "_run_gate", lambda *_args, **_kwargs: killed)

    assert landing.run(job_id) == JobState.NEEDS_AGENT

    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "gate timeout"
    assert str(job.result["detail"]).startswith("the tip run ran past 60 s")


@pytest.mark.usefixtures("unsynced")
def test_a_sync_whose_red_parent_gate_ran_no_test_stops_on_no_tests(tmp_path: Path) -> None:
    parent = Gate(command="exit 1", junit="out/*.xml", timeout=60)
    claims, landing, job_id = synced(tmp_path, parent)

    assert landing.run(job_id) == JobState.NEEDS_AGENT

    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "no tests"
    assert str(job.result["detail"]).startswith(
        "the gate ran no test (at the tip, no test report matches out/*.xml)"
    )
