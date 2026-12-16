"""The claim and the lease read print the cone each sparse repository's tree holds."""

import json
from pathlib import Path

import pytest
from lifecycle_estate import (  # noqa: F401
    add,
    git,
    make_estate,
    on_branch,
    push_main,
    stored,
    unsynced,
)
from test_sparse_cut import FILES, KEY, push_files, with_frontmatter
from test_sparse_landing import landing_estate, reviewed
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig

pytestmark = pytest.mark.usefixtures("unsynced")

runner = CliRunner()
GATE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true")
RED = Gate(failing_pattern=r"^(FAIL \S+)$", command="exit 1")


def tm_json(claims: Claims, *args: str) -> dict[str, object]:
    res = runner.invoke(app, [*args, "--json", "-C", str(claims.root)])
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def two_repos(tmp_path: Path, sparse: list[str] | None) -> Claims:
    """A spec `S` (`alvo: A`) over a task in `api` (sparse) and a task in `web` (full)."""
    repos = {
        "api": RepoConfig(push=True, sparse=sparse, gates={"main": GATE}, codegraph=False),
        "web": RepoConfig(push=True, gates={"main": GATE}, codegraph=False),
    }
    claims = make_estate(tmp_path, ("api", "web"), ProjectConfig(repos=repos))
    push_files(claims.root / "api", FILES)
    add(claims, "S", NodeKind.SPEC, review=True, fix=True)
    with_frontmatter(claims, "S", alvo="A")
    add(claims, "T1", parent="S", repo="api", status=Status.DONE)
    add(claims, "T2", parent="S", repo="web", status=Status.DONE)
    claims.nodes.save_node(stored(claims, "S").model_copy(update={"status": Status.IMPLEMENTED}))
    return claims


def test_an_implement_claim_prints_the_cone_its_tree_holds(tmp_path: Path) -> None:
    claims = make_estate(
        tmp_path,
        config=ProjectConfig(
            repos={"api": RepoConfig(push=True, sparse=KEY, gates={"main": GATE}, codegraph=False)}
        ),
    )
    push_files(claims.root / "api", FILES)
    add(claims, "S", NodeKind.SPEC, review=True, fix=True)
    with_frontmatter(claims, "S", alvo="A")
    add(claims, "T1", parent="S")

    doc = tm_json(
        claims,
        "task",
        "start",
        "T1",
        "--agent",
        "a1",
        "--session",
        "s1",
        "--worktree-dir",
        str(tmp_path / "wt"),
    )

    assert doc["sparse"] == {"api": ["cobertura/A"]}


def test_a_full_claim_prints_an_empty_map(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "T1")

    assert claims.start("T1", "a1", "s1", worktree_dir=tmp_path / "wt").sparse == {}


def test_review_and_handed_over_claims_print_each_sparse_repositorys_cone(
    tmp_path: Path,
) -> None:
    (tmp_path / "review").mkdir()
    (tmp_path / "empty").mkdir()
    (tmp_path / "land").mkdir()
    claims = two_repos(tmp_path / "review", KEY)
    review = claims.start("S", "r1", "s1")
    assert review.action == Action.REVIEW, review.reason
    assert review.sparse == {"api": ["cobertura/A"]}

    empty = two_repos(tmp_path / "empty", ["cobertura/{missing}"])
    assert empty.start("S", "r1", "s1").sparse == {"api": []}

    landing_claims, landing = landing_estate(tmp_path / "land", RED)
    api = landing_claims.root / "api"
    reviewed(landing_claims, "T1", "A")
    on_branch(api, "tm/T1", "relacoes/r.yaml", "branch\n")
    started = landing_claims.start("T1", "merger", "s1")
    assert started.action == Action.MERGE and started.sparse == {}
    assert started.job is not None
    assert landing.run(started.job) == JobState.NEEDS_AGENT
    handed = landing_claims.start("T1", "resolver", "s2")
    assert handed.action == Action.MERGE and handed.sparse == {"api": ["cobertura/A"]}


def test_an_investigate_claim_prints_an_empty_map(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(
        claims,
        "T1",
        files=["a.py"],
        status=Status.FAILED,
        step_failures=3,
        resume_at=Status.READY,
    )

    investigate = claims.start("T1", "a1", "s1")

    assert investigate.action == Action.INVESTIGATE and investigate.sparse == {}


def test_the_lease_read_rebuilds_the_map_and_never_raises(tmp_path: Path) -> None:
    claims = two_repos(tmp_path, KEY)
    assert claims.start("S", "r1", "s1").action == Action.REVIEW

    lease = tm_json(claims, "task", "get", "S")["lease"]
    assert lease["sparse"] == {"api": ["cobertura/A"]}

    with_frontmatter(claims, "S", alvo="a/b")
    broken = tm_json(claims, "task", "get", "S")["lease"]
    assert broken["sparse"] == {}


def test_an_implement_lease_reads_the_cone_of_its_tree(tmp_path: Path) -> None:
    claims = make_estate(
        tmp_path,
        config=ProjectConfig(
            repos={"api": RepoConfig(push=True, sparse=KEY, gates={"main": GATE}, codegraph=False)}
        ),
    )
    push_files(claims.root / "api", FILES)
    add(claims, "S", NodeKind.SPEC, review=True, fix=True)
    with_frontmatter(claims, "S", alvo="A")
    add(claims, "T1", parent="S")
    claims.start("T1", "a1", "s1", worktree_dir=tmp_path / "wt")

    assert tm_json(claims, "task", "get", "T1")["lease"]["sparse"] == {"api": ["cobertura/A"]}
