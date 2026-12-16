import sys
from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    git,
    make_estate,
    on_branch,
    push_main,
    stored,
    unsynced,  # noqa: F401
)

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import GateRun
from taskmanager.core.status import DecisionStatus, JobKind, JobState, Merge, Status
from taskmanager.engine import gates
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.merge.resume import RESUME_AT

pytestmark = pytest.mark.usefixtures("unsynced")

MAIN = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)

# Fails one test per fail-<name>.txt file, a test named `both` when x.txt and y.txt meet, and,
# in a baseline worktree (its name ends in `-base`), hangs on slow.txt or exits red naming
# nothing on crash.txt.
SCRIPT = """
import pathlib, sys, time
worktree = pathlib.Path(sys.argv[1])
if worktree.name.endswith("-base"):
    if (worktree / "slow.txt").exists():
        time.sleep(30)
    if (worktree / "crash.txt").exists():
        sys.exit(1)
names = [p.stem[5:] for p in worktree.glob("fail-*.txt")]
if (worktree / "x.txt").exists() and (worktree / "y.txt").exists():
    names.append("both")
cases = "".join(f'<testcase classname="suite" name="{n}"><failure/></testcase>' for n in names)
(worktree / "report.xml").write_text(
    f'<testsuite><testcase classname="suite" name="ok"/>{cases}</testsuite>'
)
sys.exit(1 if names else 0)
"""


def parent_gate(tmp_path: Path, timeout: int = 60) -> Gate:
    script = tmp_path / "parent_gate.py"
    script.write_text(SCRIPT)
    return Gate(
        command=f"{sys.executable} {script} {{worktree}}", junit="report.xml", timeout=timeout
    )


def estate(tmp_path: Path, timeout: int = 60) -> tuple[Claims, MergeJobs, Path]:
    config = ProjectConfig(
        repos={
            "api": RepoConfig(
                push=True, gates={"main": MAIN, "parent": parent_gate(tmp_path, timeout)}
            )
        }
    )
    claims = make_estate(tmp_path, config=config)
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.DONE)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    return claims, attach_landing(claims), api


def synced(claims: Claims, landing: MergeJobs) -> tuple[JobState, dict[str, object]]:
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None
    state = landing.run(first.job)
    job = claims.jobs.get(first.job)
    assert job is not None
    return state, job.result


def decision_context(claims: Claims, decision: str) -> str:
    section = claims.nodes.get_section(decision, "context")
    assert section is not None
    return section.content


def open_decisions(claims: Claims) -> list[str]:
    return [d.id for d in claims.nodes.list_nodes(NodeKind.DECISION, DecisionStatus.OPEN)]


def test_a_failure_only_the_merge_makes_goes_to_an_agent_with_no_decision(tmp_path: Path) -> None:
    claims, landing, api = estate(tmp_path)
    on_branch(api, "tm/P", "x.txt", "x\n")
    on_branch(api, "tm/Y", "y.txt", "y\n")
    push_main(api, "y.txt", "y\n")
    git(api, "branch", "-f", "tm/Y", "origin/main")

    state, result = synced(claims, landing)

    assert state == JobState.NEEDS_AGENT
    assert result["reason"] == "red"
    assert "the merge adds suite::both" in str(result["detail"])
    assert open_decisions(claims) == []


def test_a_failure_the_target_already_has_opens_a_decision_naming_its_commit_and_blocking_the_landing(
    tmp_path: Path,
) -> None:
    claims, landing, api = estate(tmp_path)
    tip = on_branch(api, "tm/P", "fail-old.txt", "x\n")
    push_main(api, "y.py", "y = 1\n")
    branch_at(api, "tm/Y")

    state, result = synced(claims, landing)

    assert state == JobState.NEEDS_AGENT
    assert result["reason"] == "parent red"
    [decision] = open_decisions(claims)
    assert claims.nodes.landing_dependencies("X") == [decision]
    context = decision_context(claims, decision)
    assert "tm/P" in context and tip[:12] in context and "old" in context
    options = claims.nodes.get_node(decision).frontmatter["decision"]["options"]  # type: ignore[union-attr]
    assert [o["key"] for o in options] == ["fixed", "abandon"]
    assert stored(claims, "X").status == Status.READY


def test_a_failure_the_source_already_has_names_the_source_commit(tmp_path: Path) -> None:
    claims, landing, api = estate(tmp_path)
    on_branch(api, "tm/P", "p.py", "p = 1\n")
    source = push_main(api, "fail-main.txt", "x\n")
    branch_at(api, "tm/Y")

    state, result = synced(claims, landing)

    assert (state, result["reason"]) == (JobState.NEEDS_AGENT, "parent red")
    [decision] = open_decisions(claims)
    context = decision_context(claims, decision)
    assert "origin/main" in context and source[:12] in context


def test_a_job_stopped_for_parent_red_resumes_at_the_gate_in_the_same_worktree(
    tmp_path: Path,
) -> None:
    claims, landing, api = estate(tmp_path)
    on_branch(api, "tm/P", "fail-old.txt", "x\n")
    push_main(api, "y.py", "y = 1\n")
    branch_at(api, "tm/Y")
    state, result = synced(claims, landing)
    assert (state, result["reason"]) == (JobState.NEEDS_AGENT, "parent red")
    [decision] = open_decisions(claims)
    claims.ops.answer_decision(decision, option="fixed")
    handed = claims.start("X", "resolver", "s2")
    assert handed.job is not None and handed.token is not None
    stopped = claims.jobs.get(handed.job)
    assert stopped is not None and stopped.worktree is not None

    resumed = landing.resume(handed.job, agent="resolver", token=handed.token)

    job = claims.jobs.get(handed.job)
    assert RESUME_AT[JobKind.SYNC]["parent red"] == "gate"
    assert job is not None and job.worktree == stopped.worktree
    assert job.result["resumed_from"]["reason"] == "parent red"
    assert resumed == JobState.NEEDS_AGENT and job.result["reason"] == "parent red"


def test_a_red_with_one_new_and_one_inherited_failure_goes_to_an_agent_for_the_new_one(
    tmp_path: Path,
) -> None:
    claims, landing, api = estate(tmp_path)
    on_branch(api, "tm/P", "fail-old.txt", "x\n")
    on_branch(api, "tm/P", "x.txt", "x\n")
    push_main(api, "y.txt", "y\n")
    branch_at(api, "tm/Y")

    state, result = synced(claims, landing)

    assert (state, result["reason"]) == (JobState.NEEDS_AGENT, "red")
    assert "the merge adds suite::both" in str(result["detail"])
    assert open_decisions(claims) == []


def test_a_parent_whose_run_names_no_failing_test_leaves_the_red_to_an_agent(
    tmp_path: Path,
) -> None:
    claims, landing, api = estate(tmp_path)
    on_branch(api, "tm/P", "fail-old.txt", "x\n")
    push_main(api, "crash.txt", "c\n")
    branch_at(api, "tm/Y")

    state, result = synced(claims, landing)

    assert (state, result["reason"]) == (JobState.NEEDS_AGENT, "red")
    assert open_decisions(claims) == []


def test_a_parent_run_past_its_timeout_stops_on_the_gate_timeout(tmp_path: Path) -> None:
    claims, landing, api = estate(tmp_path, timeout=2)
    on_branch(api, "tm/P", "fail-old.txt", "x\n")
    push_main(api, "slow.txt", "s\n")
    branch_at(api, "tm/Y")

    state, result = synced(claims, landing)

    assert (state, result["reason"]) == (JobState.NEEDS_AGENT, "gate timeout")
    assert open_decisions(claims) == []


def test_asking_again_for_the_same_parents_reports_the_decision_already_open(
    tmp_path: Path,
) -> None:
    claims, landing, api = estate(tmp_path)
    on_branch(api, "tm/P", "fail-old.txt", "x\n")
    push_main(api, "y.py", "y = 1\n")
    branch_at(api, "tm/Y")
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None
    landing.run(first.job)
    job = claims.jobs.get(first.job)
    assert job is not None

    again = landing._ask_owner(job, {"tm/P": ("a" * 40, ["old"])})
    twice = landing._ask_owner(job, {"tm/P": ("a" * 40, ["old"])})

    assert again.startswith("decision-")
    assert twice.startswith("decision-sync-red-X-") and "(" in twice


def run(code: int, failing: set[str] | None) -> GateRun:
    return GateRun(code, None if failing is None else frozenset(failing), "")


def test_parent_failures_split_a_red_tip_by_the_parent_that_owns_each_id() -> None:
    tip = run(1, {"a", "b", "c"})
    parents = {"target": run(1, {"a"}), "source": run(1, {"b", "z"})}

    assert gates.parent_failures(tip, parents) == (
        frozenset({"c"}),
        {"target": frozenset({"a"}), "source": frozenset({"b"})},
    )


def test_a_green_parent_owns_no_failure_and_an_unnamed_red_attributes_nothing() -> None:
    tip = run(1, {"a"})

    assert gates.parent_failures(tip, {"target": run(0, None)}) == (frozenset({"a"}), {})
    assert gates.parent_failures(tip, {"target": run(1, None)}) is None
    assert gates.parent_failures(run(1, None), {"target": run(1, {"a"})}) is None
