"""A landing in a repository with `repos.<repo>.sparse` merges and gates in the cone, lands what
changes outside it, and keys its base run by the cone."""

import subprocess
import sys
from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    gate_runs,
    git,
    junit_gate,
    make_estate,
    on_branch,
    push_main,
    unsynced,  # noqa: F401
)
from support.owned import job_tok
from test_sparse_cut import FILES, KEY, push_files, with_frontmatter

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Job
from taskmanager.core.status import Action, JobKind, JobState, Merge, Outcome, Status
from taskmanager.engine import gates
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.git import cone_of, cut_worktree, merge_no_ff
from taskmanager.engine.landing import Landing

pytestmark = pytest.mark.usefixtures("unsynced")

CONE_GATE = """
import pathlib, subprocess, sys
tree = pathlib.Path(sys.argv[1])
outside = subprocess.run(["git", "-C", str(tree), "cat-file", "-e", "HEAD:relacoes/r.yaml"])
ok = not (tree / "relacoes").exists() and outside.returncode == 0
ok = ok and (tree / "cobertura/A/a.yaml").exists() and (tree / "top").exists()
body = "" if ok else "<failure/>"
(tree / "report.xml").write_text(
    f'<testsuite><testcase classname="suite" name="cone">{body}</testcase></testsuite>'
)
sys.exit(0 if ok else 1)
"""


def landing_estate(tmp_path: Path, gate: Gate) -> tuple[Claims, Landing]:
    repos = {"api": RepoConfig(push=True, sparse=KEY, gates={"main": gate}, codegraph=False)}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    push_files(claims.root / "api", FILES)
    return claims, attach_landing(claims)


def reviewed(claims: Claims, node_id: str, alvo: str) -> None:
    add(claims, node_id, status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    with_frontmatter(claims, node_id, alvo=alvo)


def land(claims: Claims, landing: Landing, node_id: str) -> tuple[str, JobState]:
    merge = claims.start(node_id, "merger", "s1")
    assert merge.action == Action.MERGE and merge.job is not None, merge.reason
    return merge.job, landing.run(merge.job)


def test_a_landing_merges_and_gates_in_the_cone_and_lands_changes_outside_it(
    tmp_path: Path,
) -> None:
    script = tmp_path / "cone_gate.py"
    script.write_text(CONE_GATE)
    gate = Gate(command=f"{sys.executable} {script} {{worktree}}", junit="report.xml", timeout=60)
    claims, landing = landing_estate(tmp_path, gate)
    api = claims.root / "api"
    reviewed(claims, "T1", "A")
    on_branch(api, "tm/T1", "relacoes/r.yaml", "changed\n")
    on_branch(api, "tm/T1", "cobertura/A/a.yaml", "changed\n")

    _job, state = land(claims, landing, "T1")

    assert state == JobState.SUCCEEDED
    git(api, "fetch", "-q", "origin")
    assert git(api, "show", "origin/main:relacoes/r.yaml") == "changed"
    assert git(api, "show", "origin/main:cobertura/A/a.yaml") == "changed"


def test_a_conflict_outside_the_cone_parks_the_landing_and_add_sparse_resolves_it(
    tmp_path: Path,
) -> None:
    claims, landing = landing_estate(tmp_path, Gate(command="true", failing_pattern=r"^(X)$"))
    api = claims.root / "api"
    reviewed(claims, "T1", "A")
    on_branch(api, "tm/T1", "relacoes/r.yaml", "branch\n")
    push_main(api, "relacoes/r.yaml", "main\n")

    job_id, state = land(claims, landing, "T1")

    assert state == JobState.NEEDS_AGENT
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "conflict" and job.worktree
    tree = Path(job.worktree)
    handed = claims.start("T1", "resolver", "s2")
    assert handed.action == Action.MERGE
    (tree / "relacoes/r.yaml").write_text("both\n")
    plain = subprocess.run(
        ["git", "add", "relacoes/r.yaml"], cwd=tree, capture_output=True, check=False
    )
    assert plain.returncode == 1
    git(tree, "add", "--sparse", "relacoes/r.yaml")
    git(tree, "commit", "-q", "--no-edit")
    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.SUCCEEDED
    git(api, "fetch", "-q", "origin")
    assert git(api, "show", "origin/main:relacoes/r.yaml") == "both"


def test_a_conflict_outside_the_cone_through_a_merges_base_resolves_with_add_sparse(
    tmp_path: Path,
) -> None:
    claims, _landing = landing_estate(tmp_path, Gate(command="true", failing_pattern=r"^(X)$"))
    api = claims.root / "api"
    base = git(api, "rev-parse", "origin/main")
    branch = on_branch(api, "tm/T1", "relacoes/r.yaml", "branch\n")
    push_main(api, "relacoes/r.yaml", "main\n")
    tree = cut_worktree(
        api,
        tmp_path / "tree",
        owner=CutOwner("job", "j"),
        branch=None,
        base="origin/main",
        new_branch=False,
        detach=True,
        sparse=("cobertura/A",),
    )

    assert merge_no_ff(tree, branch, "merge", base) is False

    (tree / "relacoes").mkdir(exist_ok=True)
    (tree / "relacoes/r.yaml").write_text("both\n")
    plain = subprocess.run(
        ["git", "add", "relacoes/r.yaml"], cwd=tree, capture_output=True, check=False
    )
    assert plain.returncode == 1
    git(tree, "add", "--sparse", "relacoes/r.yaml")
    git(tree, "commit", "-q", "-m", "merge")
    assert git(tree, "show", "HEAD:relacoes/r.yaml") == "both"


def test_a_base_run_takes_the_tip_trees_cone_and_its_own_baseline_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = junit_gate(tmp_path)
    claims, landing = landing_estate(tmp_path, gate)
    api = claims.root / "api"
    for node_id, alvo in (("T1", "A"), ("T2", "B")):
        reviewed(claims, node_id, alvo)
        on_branch(api, f"tm/{node_id}", "failing.txt", "suite.broken\n")
    first, _ = land(claims, landing, "T1")
    second, _ = land(claims, landing, "T2")
    sha = git(api, "rev-parse", "origin/main")

    assert gates.baseline_key(gate, None) == gates.template_hash(gate)
    key_a, key_b = (gates.baseline_key(gate, (f"cobertura/{c}",)) for c in "AB")
    assert key_a != key_b
    assert landing.cache.get_baseline("api", sha, key_a) is not None
    assert landing.cache.get_baseline("api", sha, key_b) is not None
    assert landing.cache.get_baseline("api", sha, gates.template_hash(gate)) is None
    assert [name for name in gate_runs(tmp_path) if name.endswith("-base")] == [
        f"{first}-base",
        f"{second}-base",
    ]

    tip = cut_worktree(
        api,
        tmp_path / "tip",
        owner=CutOwner("job", "w"),
        branch=None,
        base=sha,
        new_branch=False,
        detach=True,
        sparse=("cobertura/A",),
    )
    git(tip, "sparse-checkout", "add", "relacoes")
    seen: list[tuple[str, ...] | None] = []

    def run(_gate: Gate, _job: Job, worktree: Path, *_rest: str) -> gates.GateRun:
        seen.append(cone_of(worktree))
        return gates.GateRun(0, frozenset(), "")

    monkeypatch.setattr(landing, "_run_gate", run)
    job = Job(
        kind=JobKind.LAND,
        node_id="T1",
        repo="api",
        target="main",
        step="gate",
        worktree=str(tip),
        result={"base_sha": sha},
    )
    landing._baseline(claims.jobs.create(job), gate)

    assert seen == [("cobertura/A", "relacoes")]


def test_a_value_made_invalid_after_the_claim_stops_the_landing_with_the_refusal(
    tmp_path: Path,
) -> None:
    claims, landing = landing_estate(tmp_path, Gate(command="true", failing_pattern=r"^(X)$"))
    reviewed(claims, "T1", "A")
    on_branch(claims.root / "api", "tm/T1", "top", "changed\n")
    merge = claims.start("T1", "merger", "s1")
    assert merge.job is not None
    with_frontmatter(claims, "T1", alvo="a/b")

    assert landing.run(merge.job) == JobState.NEEDS_AGENT

    job = claims.jobs.get(merge.job)
    assert job is not None and job.result["reason"] == "error"
    assert "sparse: T1's alvo = 'a/b' is not one directory name" in str(job.result["error"])
    assert not (claims.root / claims.config.worktree_dir / "land" / merge.job).exists()


def test_a_sync_merges_and_gates_in_the_cone(tmp_path: Path) -> None:
    parent = Gate(
        command="test ! -e relacoes && test -e cobertura/A/a.yaml",
        failing_pattern=r"^(X)$",
        timeout=60,
    )
    repos = {
        "api": RepoConfig(
            push=True,
            sparse=KEY,
            codegraph=False,
            gates={"main": Gate(command="true", failing_pattern=r"^(X)$"), "parent": parent},
        )
    }
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    api = claims.root / "api"
    push_files(api, FILES)
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    with_frontmatter(claims, "X", alvo="A")
    git(api, "branch", "-q", "--no-track", "tm/P", "origin/main")
    push_main(api, "relacoes/r.yaml", "landed\n")
    branch_at(api, "tm/Y")
    landing = attach_landing(claims)
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None

    assert landing.run(first.job) == JobState.SUCCEEDED

    assert git(api, "show", "tm/P:relacoes/r.yaml") == "landed"


def test_a_base_rerun_cuts_the_cone_of_the_tip_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing = landing_estate(tmp_path, Gate(command="true", failing_pattern=r"^(X)$"))
    api = claims.root / "api"
    reviewed(claims, "T1", "A")
    sha = git(api, "rev-parse", "origin/main")
    tip = cut_worktree(
        api,
        tmp_path / "tip",
        owner=CutOwner("job", "w"),
        branch=None,
        base=sha,
        new_branch=False,
        detach=True,
        sparse=("cobertura/B",),
    )
    seen: list[tuple[str, ...] | None] = []

    def rerun(_job: Job, _gate: Gate, worktree: Path, *_rest: object) -> gates.GateRun:
        seen.append(cone_of(worktree))
        return gates.GateRun(0, frozenset(), "")

    monkeypatch.setattr(landing, "_rerun", rerun)
    job = claims.jobs.create(
        Job(
            kind=JobKind.LAND,
            node_id="T1",
            repo="api",
            target="main",
            step="gate",
            worktree=str(tip),
            result={"base_sha": sha},
        )
    )

    landing._base_rerun(job, Gate(command="true", failing_pattern=r"^(X)$"), frozenset({"a"}))

    assert seen == [("cobertura/B",)]


def test_a_red_target_parked_in_a_cone_names_the_cones_baseline_key_in_its_recheck(
    tmp_path: Path,
) -> None:
    gate = junit_gate(tmp_path)
    claims, landing = landing_estate(tmp_path, gate)
    api = claims.root / "api"
    push_main(api, "failing.txt", "suite.broken\n")
    reviewed(claims, "T1", "A")
    on_branch(api, "tm/T1", "top", "changed\n")

    _job, state = land(claims, landing, "T1")

    assert state == JobState.CONDITION_UNMET
    (condition,) = claims.nodes.get_conditions("T1")
    key = gates.baseline_key(gate, ("cobertura/A",))
    assert f"--template-hash {key}" in condition.command
