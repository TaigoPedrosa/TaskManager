"""A landing's gate on the template origin repository, run by a gate script that writes a junit
report and, given a file of ids, reruns only those: what the landing does with a red tip, a green
one past its budgets, and a gate that names no failure."""

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from lifecycle_estate import add, attach_landing, section
from support.clock import FakeClock
from support.closing import closed_with_test
from support.repos import copy_repo, git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Job
from taskmanager.core.status import DecisionStatus, JobState, Outcome, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.engine import doctor, gates
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ConfigError, ConfigStore, Gate, ProjectConfig, RepoConfig
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.merge import MergeJobs
from taskmanager.web.events import Row, event_view

PATTERN = r"^((?:GATE|COVERAGE) \S+)$"
ONE = "tests/test_a.py::test_one"
TWO = "tests/test_b.py::test_two"
BASE = {"tests.txt": f"{ONE}\n{TWO}\n"}

# Control files the repository commits: tests.txt the tests that exist, red.txt those failing
# every run, flaky.txt those failing only a full run, times.txt `<id> <full s> <alone s>`, and
# gate.txt the lines a full run prints. A rerun reports a COVERAGE id failing without a run, as
# scripts/gate does.
GATE_SCRIPT = """
import pathlib, sys
def lines(name):
    path = pathlib.Path(name)
    return [line for line in path.read_text().splitlines() if line] if path.exists() else []
only = lines(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1] != "--hang" else None
red, flaky = set(lines("red.txt")), set(lines("flaky.txt"))
times = {line.split()[0]: line.split()[1:] for line in lines("times.txt")}
cases, failed = [], False
for test in lines("tests.txt"):
    if only is not None and test not in only:
        continue
    file, name = test.split("::")
    red_now = test in red or (only is None and test in flaky)
    seconds = times.get(test, ["0.1", "0.1"])[0 if only is None else 1]
    where = f'file="{file}" classname="{file.removesuffix(".py").replace("/", ".")}"'
    body = "<failure/>" if red_now else ""
    cases.append(f'<testcase {where} name="{name}" time="{seconds}">{body}</testcase>')
    failed = failed or red_now
for item in only or []:
    if item.startswith("COVERAGE "):
        cases.append(f'<testcase classname="coverage" name="{item}"><failure/></testcase>')
        failed = True
if only is None:
    for line in lines("gate.txt"):
        print(line)
        failed = True
pathlib.Path(".gate").mkdir(exist_ok=True)
pathlib.Path(".gate/report.xml").write_text("<testsuite>" + "".join(cases) + "</testsuite>")
sys.exit(1 if failed else 0)
"""

runner = CliRunner()


class Control:
    """What the patched gate process does: `wall` seconds pass on the fake clock for each run of
    the gate script, and a command holding `--hang` run on the `hang` side (`tip` or `base`) is
    past its timeout."""

    def __init__(self) -> None:
        self.wall = 0.0
        self.hang: str | None = None


@pytest.fixture
def control(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> Control:
    clock.into("taskmanager.engine.gates")
    found = Control()

    class Process(subprocess.Popen[str]):
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            self.side = "base" if str(kwargs.get("cwd", "")).endswith("-base") else "tip"
            super().__init__(args, *rest, **kwargs)

        def communicate(self, input: Any = None, timeout: float | None = None) -> Any:
            command = " ".join(map(str, self.args)) if isinstance(self.args, list) else ""
            if timeout is not None and "--hang" in command and found.hang == self.side:
                raise subprocess.TimeoutExpired(self.args, timeout)
            out = super().communicate(input, timeout)
            if "gate.py" in command:
                clock.advance(found.wall)
            return out

    monkeypatch.setattr(subprocess, "Popen", Process)
    return found


def write_script(directory: Path) -> Path:
    path = directory / "gate.py"
    path.write_text(GATE_SCRIPT)
    return path


@pytest.fixture
def script(tmp_path: Path) -> Path:
    return write_script(tmp_path)


def scripted(script: Path, hang: str = "", rerun_hang: str = "", **keys: Any) -> Gate:
    return Gate(
        command=f"{sys.executable} {script}{hang}",
        junit=".gate/*.xml",
        failing_pattern=PATTERN,
        rerun=f"{sys.executable} {script} {{failing}}{rerun_hang}",
        timeout=60,
        **keys,
    )


def write_config(root: Path, config: ProjectConfig) -> None:
    dumped = config.model_dump(mode="json", exclude_defaults=True)
    (root / ".taskmanager" / "config.yaml").write_text(yaml.safe_dump(dumped))


def configured(gate: Gate | None, **repo: Any) -> ProjectConfig:
    gated = {"main": gate} if gate else {}
    return ProjectConfig(repos={"api": RepoConfig(push=True, gates=gated, **repo)})


def _scratch(repo: Path, start: str, branch: str | None, files: dict[str, str]) -> Path:
    scratch = repo.parent / "scratch"
    where = ["--no-track", "-b", branch] if branch else ["--detach"]
    git(repo, "worktree", "add", "-q", *where, str(scratch), start)
    for path, text in files.items():
        (scratch / path).parent.mkdir(parents=True, exist_ok=True)
        (scratch / path).write_text(text)
    git(scratch, "add", "-A")
    git(scratch, "commit", "-q", "-m", branch or "main")
    return scratch


def push_base(repo: Path, files: dict[str, str]) -> str:
    """Moves `origin/main` by one commit holding `files`."""
    scratch = _scratch(repo, "origin/main", None, files)
    git(scratch, "push", "-q", "origin", "HEAD:main")
    sha = git(scratch, "rev-parse", "HEAD")
    git(repo, "worktree", "remove", "--force", str(scratch))
    git(repo, "fetch", "-q", "origin")
    return sha


def branch_with(repo: Path, branch: str, files: dict[str, str]) -> None:
    scratch = _scratch(repo, "origin/main", branch, files)
    git(repo, "worktree", "remove", "--force", str(scratch))


def open_estate(
    estate: Path, gate: Gate | None, base: dict[str, str] | None = None, **repo: Any
) -> Claims:
    """The copied estate with one pushing repository `api`, set as `repo` says, holding `base`
    on its main."""
    api = copy_repo(estate.parent / "origins" / "api.git", estate / "api")
    config = configured(gate, **repo)
    write_config(estate, config)
    push_base(api, base or BASE)
    return closed_with_test(Claims.open(estate, config))


def claimed(claims: Claims, node_id: str, files: dict[str, str]) -> tuple[MergeJobs, str]:
    """A reviewed task whose branch commits `files` over main, claimed to merge: its landing job
    is recorded, not run."""
    add(claims, node_id, status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    branch_with(claims.root / "api", f"tm/{node_id}", files)
    landing = attach_landing(claims)
    started = claims.start(node_id, "merger", "s1")
    assert started.job is not None, started.reason
    return landing, started.job


def land(claims: Claims, node_id: str, files: dict[str, str]) -> tuple[Job, JobState]:
    landing, job_id = claimed(claims, node_id, files)
    state = landing.run(job_id)
    job = claims.jobs.get(job_id)
    assert job is not None
    return job, state


def ledgered(claims: Claims, command: str) -> list[dict[str, Any]]:
    events = LedgerRepository(claims.nodes.db).after(0)
    return [
        event_view(Row("h", e), {}) | {"payload": e.payload} for e in events if e.command == command
    ]


def test_a_red_tip_whose_rerun_passes_pushes_ledgers_gate_flaky_and_the_events_tab_words_it(
    estate: Path, script: Path, control: Control
) -> None:
    claims = open_estate(estate, scripted(script))

    job, state = land(claims, "T1", {"flaky.txt": f"{ONE}\n"})

    assert state == JobState.SUCCEEDED
    (flaky,) = ledgered(claims, "gate flaky")
    assert flaky["payload"] == {"job": job.id, "repo": "api", "ids": [ONE]}
    assert (flaky["title"], flaky["body"]) == ("Gate flaky: 1 tests passed on rerun", [f"`{ONE}`"])
    merge = section(claims, "T1", "merge")
    assert "gate tip: 0.0 s, 2 tests" in merge
    assert "gate rerun: 0.0 s, 1 tests" in merge


@pytest.mark.parametrize(
    ("base", "branch", "state", "why"),
    [
        ({"red.txt": f"{ONE}\n"}, {"other.txt": "x\n"}, JobState.CONDITION_UNMET, None),
        ({}, {"red.txt": f"{ONE}\n"}, JobState.OWN_DEFECT, f"adding {ONE}"),
        (
            {},
            {
                "tests.txt": f"{ONE}\n{TWO}\ntests/test_c.py::test_new\n",
                "red.txt": "tests/test_c.py::test_new\n",
            },
            JobState.OWN_DEFECT,
            "adding tests/test_c.py::test_new",
        ),
        (
            {},
            {"gate.txt": "COVERAGE taskmanager.x:f\n"},
            JobState.OWN_DEFECT,
            "adding COVERAGE taskmanager.x:f",
        ),
    ],
    ids=["red-at-both-parks", "green-at-base", "absent-at-base", "coverage-floor"],
)
def test_a_red_tip_reruns_its_failing_ids_at_the_base_to_attribute_them(
    estate: Path,
    script: Path,
    control: Control,
    base: dict[str, str],
    branch: dict[str, str],
    state: JobState,
    why: str | None,
) -> None:
    claims = open_estate(estate, scripted(script), BASE | base)

    job, landed = land(claims, "T1", branch)

    assert landed == state
    if why is not None:
        assert why in str(job.result["finding"])
    assert ledgered(claims, "gate flaky") == []


def test_a_tip_past_its_timeout_runs_no_base_and_stops_on_the_gate_timeout(
    estate: Path, script: Path, control: Control
) -> None:
    control.hang = "tip"
    claims = open_estate(estate, scripted(script, hang=" --hang"))

    job, state = land(claims, "T1", {"red.txt": f"{ONE}\n"})

    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "gate timeout")
    assert str(job.result["detail"]).startswith("the tip run ran past 60 s")
    assert [t.split(":")[0] for t in job.result["gate_times"]] == ["gate tip"]


@pytest.mark.parametrize("side", ["tip", "base"])
def test_a_rerun_past_the_timeout_stops_on_the_gate_timeout_naming_which_rerun(
    estate: Path, script: Path, control: Control, side: str
) -> None:
    control.hang = side
    claims = open_estate(estate, scripted(script, rerun_hang=" --hang"))

    job, state = land(claims, "T1", {"red.txt": f"{ONE}\n"})

    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "gate timeout")
    assert str(job.result["detail"]).startswith(f"the {side} rerun ran past 60 s")
    assert str(job.result[side]).endswith("timed out after 60s")


@pytest.mark.parametrize(
    ("alone", "state"), [("0.5", JobState.SUCCEEDED), ("2.0", JobState.OWN_DEFECT)]
)
def test_a_slow_test_in_a_changed_file_is_charged_only_when_it_is_still_slow_alone(
    estate: Path, script: Path, control: Control, alone: str, state: JobState
) -> None:
    claims = open_estate(estate, scripted(script, test_budget=1.0))
    times = f"{ONE} 3.0 {alone}\n{TWO} 3.0 3.0\n"

    job, landed = land(claims, "T1", {"tests/test_a.py": "changed\n", "times.txt": times})

    assert landed == state
    if state == JobState.OWN_DEFECT:
        assert job.result["finding"] == (
            f"gate green, but {ONE} ran 2.0 s alone, over test_budget 1.0 s"
        )


def budget_decisions(claims: Claims) -> set[str]:
    return {
        d.id
        for d in claims.nodes.list_nodes(NodeKind.DECISION)
        if d.id.startswith("decision-gate-budget-api-main-")
    }


def landed_tip(claims: Claims) -> str:
    return git(claims.root / "api", "rev-parse", "origin/main")[:12]


def test_a_green_gate_past_its_budget_asks_once_per_tip_while_none_of_that_gate_is_open(
    estate: Path, script: Path, control: Control
) -> None:
    control.wall = 20.0
    claims = open_estate(estate, scripted(script, budget=10))

    assert land(claims, "T1", {"a.txt": "a\n"})[1] == JobState.SUCCEEDED
    first = f"decision-gate-budget-api-main-{landed_tip(claims)}"
    assert budget_decisions(claims) == {first}
    asked = claims.nodes.get_node(first)
    context = claims.nodes.get_section(first, "context")
    assert asked is not None and context is not None
    assert asked.title == (
        "The main gate on api took 20.0 s against its budget of 10 s; cut the slowest tests or "
        "raise the budget?"
    )
    assert context.content == f"The slowest tests:\n0.1 s {ONE}\n0.1 s {TWO}"
    options = [(o.key, o.description) for o in read_decision(asked).options]
    assert options == [
        ("cut", "a task cuts them; landings continue"),
        ("raise", "tm config set repos.api.gates.main.budget 20"),
    ]
    assert claims.nodes.get_blocked_by(first) == []

    land(claims, "T2", {"b.txt": "b\n"})
    assert budget_decisions(claims) == {first}

    claims.ops.answer_decision(first, "cut")
    land(claims, "T3", {"c.txt": "c\n"})
    second = f"decision-gate-budget-api-main-{landed_tip(claims)}"
    assert budget_decisions(claims) == {first, second}
    asked_again = claims.nodes.get_node(second)
    assert asked_again is not None and asked_again.status == DecisionStatus.OPEN


def test_a_gate_naming_no_failure_holds_its_repository_and_stops_a_landing_reaching_it(
    estate: Path,
) -> None:
    claims = open_estate(estate, Gate(command="true", failing_pattern=PATTERN))
    _, job_id = claimed(claims, "T1", {"a.txt": "a\n"})
    bare = configured(Gate(command="true"))
    write_config(estate, bare)
    add(claims, "T2")
    hold = "repos.api.gates.main declares neither junit nor failing_pattern"

    discovered = runner.invoke(app, ["wave", "discover", "--session", "s", "-C", str(estate)])
    refused = runner.invoke(
        app, ["task", "start", "T2", "--agent", "a", "--session", "s", "-C", str(estate)]
    )
    landing = MergeJobs(
        estate, bare, claims, CacheRepository(claims.nodes.db), claims.jobs, detach=False
    )
    state = landing.run(job_id)

    assert discovered.exit_code == 0 and hold in discovered.output
    assert refused.exit_code == 3 and hold in refused.output
    job = claims.jobs.get(job_id)
    assert job is not None and state == JobState.NEEDS_AGENT
    assert job.result["reason"] == "no gate" and hold in str(job.result["detail"])
    assert [f.name for f in doctor._gate_facts(estate, True)] == ["repos.api.gates.main"]


@pytest.mark.parametrize(
    ("key", "value", "refusal"),
    [
        ("command", "systemd-run --user --scope make test", "a gate command carries no wrapper"),
        ("rerun", "systemd-run --scope make {failing}", "a gate command carries no wrapper"),
        ("rerun", "make rerun", "must contain {failing}"),
        ("timeout", "601", "less than or equal to 600"),
        ("budget", "121", "budget must not exceed timeout (121 > 120)"),
        ("test_budget", "200", "test_budget must not exceed budget (200.0 > 180)"),
    ],
)
def test_config_set_refuses_a_wrapped_gate_and_a_limit_past_its_bound(
    tmp_path: Path, key: str, value: str, refusal: str
) -> None:
    store = ConfigStore(tmp_path)
    store.set("repos.api.gates.main.command", "make test")
    store.set("repos.api.gates.main.timeout", "120")

    with pytest.raises(ConfigError) as refused:
        store.set(f"repos.api.gates.main.{key}", value)

    assert refusal in str(refused.value)
    assert store.project().repos["api"].gates["main"].budget == 180


def test_a_gate_s_timeout_defaults_to_600_and_its_budgets_to_180_and_5() -> None:
    gate = Gate(command="make test")

    assert (gate.timeout, gate.budget, gate.test_budget, gate.rerun) == (600, 180, 5.0, None)


@pytest.fixture
def doctored(estate: Path) -> Path:
    api = copy_repo(estate.parent / "origins" / "api.git", estate / "api")
    (api / "scripts").mkdir()
    (api / "scripts" / "gate").write_text("")
    (api / ".github" / "workflows").mkdir(parents=True)
    main = Gate(command="scripts/gate --workers 4", junit=".gate/*.xml")
    config = ProjectConfig(
        repos={
            "api": RepoConfig(gates={"main": main, "parent": Gate(command="true")}),
            "web": RepoConfig(),
        }
    )
    write_config(estate, config)
    run = gates.GateRun(0, frozenset(), "", seconds=200.0, cases=tuple(_cases(3)))
    with DatabaseManager(estate / ".taskmanager") as manager:
        CacheRepository(manager).put_gate_run(
            "api", "t1", gates.template_hash(main), "tip", run, []
        )
    return estate


def _cases(count: int) -> list[gates.GateCase]:
    return [gates.GateCase(f"t::{n}", str(n), 1.0, False) for n in range(count)]


@pytest.mark.parametrize("ci_runs", ["uv run pytest", "scripts/gate --workers auto"])
def test_doctor_prints_each_gate_s_latest_green_run_against_its_budget_and_ci_parity(
    doctored: Path, ci_runs: str
) -> None:
    workflow = {"name": "ci", "jobs": {"gates": {"steps": [{"run": ci_runs}]}}}
    (doctored / "api" / ".github" / "workflows" / "ci.yml").write_text(yaml.safe_dump(workflow))

    lines = [f.line() for f in doctor._gate_facts(doctored, True)]

    timed = (
        "repos.api.gates.main time: 200.0 s, 3 tests against budget 180 s (recommended) -> "
        "cut the slowest tests, or tm config set repos.api.gates.main.budget 200"
    )
    bare = (
        "repos.api.gates.parent: declares neither junit nor failing_pattern (recommended) -> "
        'tm config set repos.api.gates.parent.failing_pattern "<a pattern whose one group '
        "captures a failing test's id>\""
    )
    expected = [timed, bare]
    if ci_runs == "uv run pytest":
        expected.insert(
            1,
            "repos.api.gates.main CI parity: no .github/workflows/*.yml run: line names "
            "scripts/gate (recommended) -> run scripts/gate in CI, as the gate does",
        )
    assert lines == expected
