import shlex
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest
from support.clock import FakeClock
from support.closing import closed_with_test
from support.descriptors import open_descriptors
from support.repos import copy_repo, git
from test_gate_attribution import ONE, land, open_estate, push_base, scripted, write_script

from taskmanager.core import models
from taskmanager.core.status import JobState
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import gates
from taskmanager.engine.config import ConfigStore, Gate
from taskmanager.engine.gates import GateCase, GateRun

JUNIT = (
    '<testsuite><testcase classname="s" name="a"><failure/></testcase>'
    '<testcase classname="s" name="b"><error/></testcase>'
    '<testcase classname="s" name="c"/></testsuite>'
)


def test_a_gate_run_is_the_type_the_baseline_cache_stores() -> None:
    assert gates.GateRun is models.GateRun


def test_render_quotes_every_value_spliced_into_the_command() -> None:
    rendered = gates.render(
        "run {worktree} --task-id {node} < {failing}", worktree="/w t", node="T1"
    )
    assert rendered == "run '/w t' --task-id T1 < {failing}"


@pytest.mark.parametrize(
    "change",
    [
        {"command": "make check"},
        {"junit": "report.xml"},
        {"tests_ran": r"(\d+) passed"},
        {"failing_pattern": r"^FAIL (\S+)"},
    ],
)
def test_the_template_hash_changes_with_each_field_a_run_is_read_with(
    change: dict[str, str],
) -> None:
    gate = Gate(command="make {worktree}")
    assert gates.template_hash(gate) == gates.template_hash(Gate(command="make {worktree}"))
    assert gates.template_hash(gate) != gates.template_hash(gate.model_copy(update=change))


def test_the_template_hash_ignores_limits_and_the_rerun_but_not_the_failing_id_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = Gate(command="make test")
    limits = {"timeout": 5, "budget": 5, "test_budget": 1.0, "rerun": "make {failing}"}
    before = gates.template_hash(gate)

    assert gates.template_hash(gate.model_copy(update=limits)) == before
    monkeypatch.setattr(gates, "FAILING_ID_FORM", gates.FAILING_ID_FORM + 1)
    assert gates.template_hash(gate) != before


@pytest.mark.parametrize(
    ("classname", "file", "read_as", "cwd_as"),
    [
        ("tests.unit.test_x", "tests/unit/test_x.py", "tests/unit/test_x.py::test_a", "land"),
        (
            "tests.unit.test_x.TestY",
            "tests/unit/test_x.py",
            "tests/unit/test_x.py::TestY::test_a",
            "land",
        ),
        ("test", "{land}/tests/web/x.test.mjs", "tests/web/x.test.mjs::test_a", "land"),
        ("tests.unit.test_xy", "tests/unit/test_x.py", "tests/unit/test_x.py::test_a", "land"),
        ("s", None, "s::test_a", "land"),
        ("test", "{land}/tests/web/x.test.mjs", "tests/web/x.test.mjs::test_a", "estate/../land"),
        ("test", "{land}/tests/web/x.test.mjs", "tests/web/x.test.mjs::test_a", "link"),
        ("test", "{outside}/x.test.mjs", "{outside}/x.test.mjs::test_a", "land"),
    ],
    ids=[
        "module",
        "class",
        "absolute-node-file",
        "other-module",
        "no-file",
        "dotdot-cwd",
        "symlinked-cwd",
        "outside-cwd",
    ],
)
def test_a_testcase_naming_its_file_is_read_in_the_form_a_runner_reruns(
    tmp_path: Path, classname: str, file: str | None, read_as: str, cwd_as: str
) -> None:
    land = tmp_path / "land"
    land.mkdir()
    (tmp_path / "estate").mkdir()
    (tmp_path / "link").symlink_to(land)
    outside = tmp_path / "outside"
    paths = {"land": str(land), "outside": str(outside)}
    named = file.format(**paths) if file else None
    assert gates.case_id(tmp_path / cwd_as, classname, "test_a", named) == read_as.format(**paths)


def test_a_red_gate_reads_its_failing_set_and_each_case_s_seconds_from_junit(
    tmp_path: Path,
) -> None:
    report = JUNIT.replace('name="c"', 'name="c" time="2.5"')
    command = f"mkdir -p out && printf '%s' '{report}' > out/report.xml; exit 1"
    run = gates.run_gate(command, tmp_path, 10, "out/*.xml")
    assert run.exit_code == 1
    assert run.failing == frozenset({"s::a", "s::b"})
    assert gates.slowest(run, 2) == [("s::c", 2.5), ("s::a", 0.0)]


def test_a_report_left_by_an_earlier_run_is_not_read_as_this_one(tmp_path: Path) -> None:
    (tmp_path / "report.xml").write_text(JUNIT)
    run = gates.run_gate("exit 1", tmp_path, 10, "report.xml")
    assert run.failing is None
    assert not (tmp_path / "report.xml").exists()


def test_a_red_gate_whose_report_names_no_failure_is_unattributable(tmp_path: Path) -> None:
    passing = '<testsuite><testcase classname="s" name="a"/></testsuite>'
    command = f"printf '%s' '{passing}' > report.xml; exit 2"
    assert gates.run_gate(command, tmp_path, 10, "report.xml").failing is None


def test_a_report_is_found_under_a_worktree_whose_path_holds_glob_characters(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "app[v2]*?"
    worktree.mkdir()
    command = f"mkdir target && printf %s {shlex.quote(JUNIT)} > target/r.xml; exit 1"

    run = gates.run_gate(command, worktree, 60, "target/*.xml")

    assert run.failing == {"s::a", "s::b"}


def test_a_gate_past_its_timeout_is_killed_with_its_children_and_exits_124(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    clock.into("taskmanager.engine.gates")
    started: list[subprocess.Popen[str]] = []

    class Expiring(subprocess.Popen[str]):
        def communicate(self, input: Any = None, timeout: float | None = None) -> Any:
            if timeout is not None:
                started.append(self)
                raise subprocess.TimeoutExpired(self.args, timeout)
            return super().communicate(input)

    monkeypatch.setattr(gates.subprocess, "Popen", Expiring)

    run = gates.run_gate("sleep 30 & sleep 30; wait", tmp_path, 7, None)

    assert (run.exit_code, run.timed_out, run.seconds) == (124, True, 0.0)
    assert run.tail.endswith("timed out after 7s")
    assert started[0].returncode == -signal.SIGKILL


def test_a_gate_run_s_seconds_are_read_from_the_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    clock.into("taskmanager.engine.gates")

    class Slow(subprocess.Popen[str]):
        def communicate(self, input: Any = None, timeout: float | None = None) -> Any:
            out = super().communicate(input, timeout)
            clock.advance(42.5)
            return out

    monkeypatch.setattr(gates.subprocess, "Popen", Slow)

    assert gates.run_gate("true", tmp_path, 60, None).seconds == 42.5


def test_a_gate_is_killed_with_its_children_when_the_landing_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[subprocess.Popen[str]] = []

    class Stopped(subprocess.Popen[str]):
        def communicate(self, *args: object, **kwargs: object) -> tuple[str, str]:
            started.append(self)
            raise SystemExit(143)

    monkeypatch.setattr(gates.subprocess, "Popen", Stopped)

    with pytest.raises(SystemExit):
        gates.run_gate("sleep 60", tmp_path, 120, None)

    try:
        assert started[0].wait(timeout=10) == -signal.SIGKILL
    finally:
        started[0].kill()


def test_a_stopped_gate_closes_its_output_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[subprocess.Popen[str]] = []

    class Stopped(subprocess.Popen[str]):
        def communicate(self, *args: object, **kwargs: object) -> tuple[str, str]:
            started.append(self)
            raise SystemExit(143)

    monkeypatch.setattr(gates.subprocess, "Popen", Stopped)
    before = open_descriptors()

    try:
        with pytest.raises(SystemExit):
            gates.run_gate("sleep 60", tmp_path, 120, None)

        stdout = started[0].stdout
        assert stdout is not None and stdout.closed
        opened = {
            fd: target
            for fd, target in open_descriptors().items()
            if target.startswith("pipe:") and before.get(fd) != target
        }
        assert not opened
    finally:
        started[0].kill()


def _run(code: int, failing: str | None = None) -> GateRun:
    return GateRun(code, None if failing is None else frozenset(failing.split()), "")


@pytest.mark.parametrize(
    ("tip", "base", "verdict"),
    [
        (_run(0), _run(1, "a"), "push"),
        (_run(1, "a"), _run(0, ""), "own_defect"),
        (_run(1), _run(1), "unattributed"),
        (_run(1, "a"), _run(1), "unattributed"),
        (_run(1), _run(1, "a"), "unattributed"),
        (_run(1, "a"), _run(1, "a b"), "push"),
        (_run(1, "a"), _run(1, "a"), "red_target"),
        (_run(1, "a c"), _run(1, "a"), "own_defect"),
        (_run(1, "c"), _run(1, "a"), "own_defect"),
    ],
)
def test_a_red_tip_is_attributed_against_the_baseline(
    tip: GateRun, base: GateRun, verdict: str
) -> None:
    assert gates.attribute(tip, base) == verdict


def test_a_rerun_reads_each_id_from_its_testcase_or_its_name_and_leaves_an_unreported_id_out() -> (
    None
):
    cases = (
        GateCase("tests/a.py::t1", "t1", 0.1, False),
        GateCase("tests/a.py::t2", "t2", 0.1, True),
        GateCase("gate::GATE mypy", "GATE mypy", 0.0, True),
    )
    run = GateRun(1, frozenset({"tests/a.py::t2", "COVERAGE m:f"}), "", cases=cases)
    ids = ["tests/a.py::t1", "tests/a.py::t2", "GATE mypy", "COVERAGE m:f", "tests/b.py::gone"]

    assert gates.outcomes(run, ids) == {
        "tests/a.py::t1": False,
        "tests/a.py::t2": True,
        "GATE mypy": True,
        "COVERAGE m:f": True,
    }


@pytest.mark.parametrize(
    ("run", "could_not"),
    [
        (GateRun(2, None, ""), True),
        (GateRun(1, frozenset({"x"}), ""), False),
        (GateRun(1, frozenset(), "", cases=(GateCase("t", "t", 0.0, True),)), False),
        (GateRun(0, None, ""), False),
    ],
)
def test_a_red_rerun_that_reported_nothing_could_not_run(run: GateRun, could_not: bool) -> None:
    assert gates.could_not_run(run) is could_not


def test_the_slowest_cases_are_kept_up_to_their_count_slowest_first() -> None:
    cases = tuple(GateCase(f"t{n}", f"t{n}", float(n), False) for n in range(5))
    run = GateRun(0, frozenset(), "", cases=cases)

    assert gates.slowest(run, 2) == [("t4", 4.0), ("t3", 3.0)]


def test_the_failing_ids_are_written_one_per_line_where_failing_points(tmp_path: Path) -> None:
    listed = gates.write_failing(tmp_path, ["b::y", "GATE mypy", "a::x"])

    assert listed == tmp_path / ".gate" / "failing.txt"
    assert listed.read_text() == "GATE mypy\na::x\nb::y\n"


def test_each_gate_run_is_recorded_and_a_rerun_never_becomes_a_baseline(
    estate: Path, tmp_path: Path
) -> None:
    gate = scripted(write_script(tmp_path))
    claims = open_estate(estate, gate, {"tests.txt": f"{ONE}\n", "red.txt": f"{ONE}\n"})
    base = git(claims.root / "api", "rev-parse", "origin/main")

    _, state = land(claims, "T1", {"other.txt": "x\n"})

    assert state == JobState.CONDITION_UNMET
    cache = CacheRepository(claims.nodes.db)
    assert cache.get_baseline("api", base, gates.template_hash(gate)) is None
    with claims.nodes.db.get_cache_connection() as conn:
        rows = conn.execute("SELECT which, exit_code, tests_ran FROM gate_runs").fetchall()
    assert sorted(rows) == [("rerun", 1, 1), ("rerun", 1, 1), ("tip", 1, 1)]


@pytest.fixture
def red(estate: Path) -> tuple[CacheRepository, Path, str]:
    api = copy_repo(estate.parent / "origins" / "api.git", estate / "api")
    ConfigStore(estate).set("repos.api.push", "true")
    return (
        CacheRepository(closed_with_test(DatabaseManager(estate / ".taskmanager"))),
        api,
        git(api, "rev-parse", "origin/main"),
    )


PARKED = GateRun(1, frozenset({"s::a"}), "")


@pytest.mark.parametrize(
    ("moves", "later", "cleared"),
    [
        (False, None, False),
        (True, None, True),
        (True, GateRun(0, frozenset(), ""), True),
        (True, GateRun(1, frozenset({"s::a", "s::b"}), ""), False),
        (True, GateRun(1, frozenset({"s::b"}), ""), True),
    ],
)
def test_a_red_target_clears_once_main_moves_past_the_parked_failures(
    red: tuple[CacheRepository, Path, str], moves: bool, later: GateRun | None, cleared: bool
) -> None:
    cache, api, sha = red
    cache.put_baseline("api", sha, "h", PARKED)
    if moves:
        current = push_base(api, {"next.txt": "n\n"})
        if later is not None:
            cache.put_baseline("api", current, "h", later)
    assert gates.red_target_cleared(cache, api, "api", sha, "h", "main", remote=True) is cleared


def red_target_args(root: Path, sha: str, *where: str) -> list[str]:
    args = ["red-target", "--root", str(root), "--repo", "api", "--sha", sha]
    return [*args, "--template-hash", "h", *where]


@pytest.mark.parametrize("where", [("--target", "main"), ()], ids=["target-main", "no-target"])
def test_a_red_target_condition_naming_no_read_reads_main_on_origin(
    red: tuple[CacheRepository, Path, str], estate: Path, where: tuple[str, ...]
) -> None:
    cache, api, sha = red
    cache.put_baseline("api", sha, "h", PARKED)
    args = red_target_args(estate, sha, *where)
    assert gates.main(args) == 1
    push_base(api, {"next.txt": "n\n"})
    assert gates.main(args) == 0


@pytest.mark.parametrize(
    ("target", "where"),
    [("main", ("--local",)), ("tm/P", ()), ("tm/P", ("--local",))],
    ids=["local-main", "container-naming-no-read", "local-container"],
)
def test_a_red_target_read_in_the_clone_clears_only_once_its_local_branch_moves(
    red: tuple[CacheRepository, Path, str], estate: Path, target: str, where: tuple[str, ...]
) -> None:
    cache, api, sha = red
    cache.put_baseline("api", sha, "h", PARKED)
    git(api, "update-ref", f"refs/heads/{target}", sha)
    args = red_target_args(estate, sha, "--target", target, *where)
    moved = push_base(api, {"next.txt": "n\n"})
    assert gates.main(args) == 1
    git(api, "update-ref", f"refs/heads/{target}", moved)
    assert gates.main(args) == 0


@pytest.mark.parametrize(("remote", "cleared"), [(True, 0), (False, 1)])
def test_a_stored_red_target_command_reads_its_target_where_it_was_parked(
    red: tuple[CacheRepository, Path, str], estate: Path, remote: bool, cleared: int
) -> None:
    cache, api, sha = red
    cache.put_baseline("api", sha, "h", PARKED)
    command = gates.red_target_command(estate, "api", sha, "h", "main", remote=remote)
    push_base(api, {"next.txt": "n\n"})
    assert gates.main(shlex.split(command)[3:]) == cleared
