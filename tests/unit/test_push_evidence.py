from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    git,
    make_estate,
    on_branch,
    push_main,
    unsynced,  # noqa: F401
)
from support.owned import job_tok, owned_args
from typer.testing import CliRunner

from taskmanager.cli.commands import job as job_cmd
from taskmanager.cli.main import app
from taskmanager.core.status import Action, JobState, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import Landing

pytestmark = pytest.mark.usefixtures("unsynced")

FAILING = Gate(failing_pattern=r"^(FAIL \S+)$", command="exit 1", junit=None, timeout=60)


@pytest.fixture
def unattributed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Claims, Landing, str, Path]:
    repos = {"api": RepoConfig(push=True, gates={"main": FAILING})}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    landing = attach_landing(claims, False)
    landing.sleep = lambda seconds: None
    monkeypatch.setattr(job_cmd, "_landing", lambda root, agent=None: landing)
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    on_branch(claims.root / "api", "tm/T1", "app.py", "branch\n")
    push_main(claims.root / "api", "app.py", "main\n")
    job_id = claims.start("T1", "merger", "s1").job
    assert job_id is not None
    assert landing.run(job_id) == JobState.NEEDS_AGENT
    handed = claims.start("T1", "resolver", "s2")
    assert handed.action == Action.MERGE and handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "app.py").write_text("both\n")
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-q", "--no-edit")
    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.NEEDS_AGENT
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "unattributed"
    assert claims.start("T1", "agent", "s3").action == Action.MERGE
    return claims, landing, job_id, worktree


def resume(claims: Claims, job_id: str, *args: str) -> tuple[int, str]:
    done = CliRunner().invoke(
        app, [*owned_args(claims.root, ("job", "resume", job_id, *args)), "-C", str(claims.root)]
    )
    return done.exit_code, done.output


def pushes_on_red(claims: Claims) -> list[dict[str, object]]:
    return [
        e.payload for e in claims.ops.ledger_repo.list_events("T1") if e.command == "push on red"
    ]


def test_an_equal_pair_parks_the_job_on_the_red_target(
    unattributed: tuple[Claims, Landing, str, Path],
) -> None:
    claims, _, job_id, _ = unattributed

    code, output = resume(claims, job_id, "--push", "--tip-failing", "a,b", "--base-failing", "b,a")

    assert code == 0, output
    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.CONDITION_UNMET
    assert job.result["red_target"]["failing"] == ["a", "b"]
    assert pushes_on_red(claims) == []


def test_an_empty_pair_parks_the_job_on_the_red_target(
    unattributed: tuple[Claims, Landing, str, Path],
) -> None:
    claims, _, job_id, _ = unattributed

    code, output = resume(claims, job_id, "--push", "--tip-failing", "", "--base-failing", "")

    assert code == 0, output
    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.CONDITION_UNMET
    assert pushes_on_red(claims) == []


def test_a_strict_subset_moves_the_target_and_ledgers_the_push(
    unattributed: tuple[Claims, Landing, str, Path], tmp_path: Path
) -> None:
    claims, _, job_id, _ = unattributed
    tip = tmp_path / "tip.txt"
    tip.write_text("a\n")

    code, output = resume(
        claims, job_id, "--push", "--tip-failing", f"@{tip}", "--base-failing", "a,b"
    )

    assert code == 0, output
    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.SUCCEEDED
    assert pushes_on_red(claims) == [
        {"job": job_id, "tip_failing": ["a"], "base_failing": ["a", "b"], "agent": "agent"}
    ]


def test_an_id_only_the_tip_fails_is_the_nodes_own_defect(
    unattributed: tuple[Claims, Landing, str, Path],
) -> None:
    claims, _, job_id, _ = unattributed

    code, output = resume(claims, job_id, "--push", "--tip-failing", "a,c", "--base-failing", "a")

    assert code == 0, output
    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.OWN_DEFECT
    assert "adding c" in str(job.result["finding"])
    assert pushes_on_red(claims) == []


@pytest.mark.parametrize(
    "given", [[], ["--tip-failing", "a"], ["--base-failing", "a"]], ids=["none", "tip", "base"]
)
def test_push_without_both_sets_is_refused_naming_them(
    unattributed: tuple[Claims, Landing, str, Path], given: list[str]
) -> None:
    claims, _, job_id, _ = unattributed

    code, output = resume(claims, job_id, "--push", *given)

    assert code != 0
    assert "--tip-failing" in output and "--base-failing" in output
    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.NEEDS_AGENT


def test_the_sets_without_push_are_refused(
    unattributed: tuple[Claims, Landing, str, Path],
) -> None:
    claims, _, job_id, _ = unattributed

    code, output = resume(claims, job_id, "--tip-failing", "a")

    assert code != 0 and "go with --push" in output


def test_a_set_file_that_cannot_be_read_is_refused(
    unattributed: tuple[Claims, Landing, str, Path], tmp_path: Path
) -> None:
    claims, _, job_id, _ = unattributed

    code, output = resume(
        claims, job_id, "--push", "--tip-failing", f"@{tmp_path / 'absent'}", "--base-failing", "a"
    )

    assert code != 0 and "cannot read" in output


def test_push_answers_an_unattributed_stop_only(
    unattributed: tuple[Claims, Landing, str, Path],
) -> None:
    claims, _, job_id, _ = unattributed
    job = claims.jobs.get(job_id)
    assert job is not None
    job.result["reason"] = "red"
    claims.jobs.set_state(job)

    code, output = resume(claims, job_id, "--push", "--tip-failing", "a", "--base-failing", "a,b")

    assert code != 0 and "unattributed" in output
    assert pushes_on_red(claims) == []


def test_a_red_target_verdict_with_the_gate_gone_is_refused(
    unattributed: tuple[Claims, Landing, str, Path],
) -> None:
    claims, _, job_id, _ = unattributed
    claims.config.repos["api"].gates.clear()

    code, output = resume(claims, job_id, "--push", "--tip-failing", "a", "--base-failing", "a")

    assert code != 0 and "gates.main is not configured" in output
