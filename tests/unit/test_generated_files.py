"""A conflict made only of the files `repos.<repo>.generated` names is rebuilt by tm's own run of
the repository's commands; any other conflict still stops for an agent."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    git,
    make_estate,
    on_branch,
    push_main,
    unsynced,  # noqa: F401
)
from test_sparse_cut import push_files
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Merge, Outcome, Status
from taskmanager.engine.config import ConfigStore, Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import generated

pytestmark = pytest.mark.usefixtures("unsynced")

REBUILD = "cp deps.in deps.lock"
GATE = Gate(command="true", failing_pattern=r"^(X)$", timeout=60)
BASE = {"deps.in": "base\n", "deps.lock": "base\n", "src.txt": "s\n"}


def landing_estate(tmp_path: Path, generated_: dict[str, str]) -> tuple:
    repos = {
        "api": RepoConfig(
            push=True,
            codegraph=False,
            gates={"main": GATE, "parent": GATE},
            generated=generated_,
        )
    }
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    push_files(claims.root / "api", BASE)
    return claims, attach_landing(claims)


def reviewed(claims, node_id: str) -> None:
    add(claims, node_id, status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)


def land(claims, landing, node_id: str) -> tuple[str, JobState]:
    merge = claims.start(node_id, "merger", "s1")
    assert merge.action == Action.MERGE and merge.job is not None, merge.reason
    return merge.job, landing.run(merge.job)


def conflict_on_lock(api: Path, branch: str = "tm/T1") -> None:
    on_branch(api, branch, "deps.in", "branch\n")
    on_branch(api, branch, "deps.lock", "branch lock\n")
    push_main(api, "deps.lock", "main lock\n")


def test_a_lockfile_conflict_is_rebuilt_through_generated_and_lands(tmp_path: Path) -> None:
    claims, landing = landing_estate(tmp_path, {"deps.lock": REBUILD})
    api = claims.root / "api"
    reviewed(claims, "T1")
    conflict_on_lock(api)

    _, state = land(claims, landing, "T1")

    assert state == JobState.SUCCEEDED
    git(api, "fetch", "-q", "origin")
    assert git(api, "show", "origin/main:deps.lock") == "branch"
    assert git(api, "show", "origin/main:deps.in") == "branch"


def test_a_conflict_with_a_file_no_glob_matches_stops_for_an_agent(tmp_path: Path) -> None:
    claims, landing = landing_estate(tmp_path, {"deps.lock": REBUILD})
    api = claims.root / "api"
    reviewed(claims, "T1")
    conflict_on_lock(api)
    on_branch(api, "tm/T1", "src.txt", "branch src\n")
    push_main(api, "src.txt", "main src\n")

    job_id, state = land(claims, landing, "T1")

    assert state == JobState.NEEDS_AGENT
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "conflict"
    assert "<<<<<<<" in (Path(job.worktree) / "deps.lock").read_text()


def test_a_command_that_fails_leaves_the_conflict_for_an_agent(tmp_path: Path) -> None:
    claims, landing = landing_estate(tmp_path, {"deps.lock": "exit 3"})
    api = claims.root / "api"
    reviewed(claims, "T1")
    conflict_on_lock(api)

    job_id, state = land(claims, landing, "T1")

    assert state == JobState.NEEDS_AGENT
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "conflict"
    assert "<<<<<<<" in (Path(job.worktree) / "deps.lock").read_text()
    assert "deps.lock" in git(Path(job.worktree), "diff", "--name-only", "--diff-filter=U")


def test_a_target_that_moves_during_the_gate_is_merged_in_and_its_lockfile_conflict_rebuilt(
    tmp_path: Path,
) -> None:
    seen = tmp_path / "seen"
    claims, _ = landing_estate(tmp_path, {"deps.lock": f"cp deps.lock {seen}; {REBUILD}"})
    api = claims.root / "api"
    origin = git(api, "remote", "get-url", "origin")
    mover = tmp_path / "mover"
    marker = tmp_path / "moved"
    command = (
        f"test -e {marker} || {{ touch {marker} && git clone -q {origin} {mover} && "
        f"cd {mover} && echo 'main lock' > deps.lock && "
        "git -c user.email=t@t -c user.name=t commit -qam moved && git push -q origin HEAD:main; }"
    )
    claims.config.repos["api"].gates["main"] = Gate(command=command, failing_pattern=r"^(X)$")
    landing = attach_landing(claims)
    reviewed(claims, "T1")
    on_branch(api, "tm/T1", "deps.in", "branch\n")
    on_branch(api, "tm/T1", "deps.lock", "branch lock\n")

    _, state = land(claims, landing, "T1")

    assert state == JobState.SUCCEEDED
    git(api, "fetch", "-q", "origin")
    assert git(api, "show", "origin/main:deps.lock") == "branch"
    assert seen.read_text() == "main lock\n"


def test_a_sync_conflict_on_a_generated_file_is_rebuilt(tmp_path: Path) -> None:
    claims, _ = landing_estate(tmp_path, {"deps.lock": REBUILD})
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    on_branch(api, "tm/P", "deps.in", "plan\n")
    on_branch(api, "tm/P", "deps.lock", "plan lock\n")
    push_main(api, "deps.lock", "main lock\n")
    branch_at(api, "tm/Y")
    landing = attach_landing(claims)
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None

    assert landing.run(first.job) == JobState.SUCCEEDED

    assert git(api, "show", "tm/P:deps.lock") == "plan"


def test_a_repository_the_config_does_not_name_stops_a_conflict_for_an_agent(
    tmp_path: Path,
) -> None:
    claims, landing = landing_estate(tmp_path, {"deps.lock": REBUILD})
    api = claims.root / "api"
    on_branch(api, "side", "deps.lock", "side\n")
    push_main(api, "deps.lock", "main\n")
    work = tmp_path / "work"
    git(api, "worktree", "add", "-q", "--detach", str(work), "origin/main")

    merged = landing._merge(SimpleNamespace(repo="elsewhere"), work, "side", "m")

    assert merged is False
    assert "deps.lock" in git(work, "diff", "--name-only", "--diff-filter=U")


def test_a_merge_with_no_gate_configured_still_rebuilds_a_generated_conflict(
    tmp_path: Path,
) -> None:
    repos = {"api": RepoConfig(push=True, codegraph=False, generated={"deps.lock": REBUILD})}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    api = claims.root / "api"
    push_files(api, BASE)
    landing = attach_landing(claims)
    on_branch(api, "side", "deps.in", "side\n")
    on_branch(api, "side", "deps.lock", "side lock\n")
    push_main(api, "deps.lock", "main lock\n")
    work = tmp_path / "work"
    git(api, "worktree", "add", "-q", "--detach", str(work), "origin/main")
    job = SimpleNamespace(repo="api", id="J1")

    merged = landing._merge(job, work, "side", "m")

    assert merged is True
    assert (work / "deps.lock").read_text() == "side\n"


def repo_in_conflict(tmp_path: Path, files: dict[str, tuple[str, str]]) -> Path:
    """A clone on `main` with `feature` merging in: each file maps to its (main, feature) text,
    an empty one meaning the side deletes it."""
    repo = tmp_path / "plain"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    for name in files:
        (repo / name).write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "feature")
    change(repo, {n: t[1] for n, t in files.items()})
    git(repo, "checkout", "-q", "main")
    change(repo, {n: t[0] for n, t in files.items()})
    subprocess.run(["git", "merge", "feature"], cwd=repo, capture_output=True, check=False)
    return repo


def change(repo: Path, texts: dict[str, str]) -> None:
    for name, text in texts.items():
        if text:
            (repo / name).write_text(text)
        else:
            (repo / name).unlink()
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")


def run(repo: Path, globs: dict[str, str], side: Literal["ours", "theirs"] = "ours") -> bool:
    return generated.rebuild(repo, globs, side, 30, [], repo / "log")


def test_each_distinct_command_runs_once_over_every_path_it_covers(tmp_path: Path) -> None:
    repo = repo_in_conflict(tmp_path, {"a.lock": ("m1\n", "f1\n"), "b.lock": ("m2\n", "f2\n")})
    count = tmp_path / "count"
    command = f"echo x >> {count}; echo done > a.lock; echo done > b.lock"

    assert run(repo, {"a.lock": command, "b.lock": command}) is True

    assert count.read_text() == "x\n"
    assert git(repo, "show", "HEAD:a.lock") == "done"
    assert git(repo, "show", "HEAD:b.lock") == "done"
    assert git(repo, "rev-list", "--parents", "-n1", "HEAD").count(" ") == 2


@pytest.mark.parametrize(("side", "taken"), [("ours", "main\n"), ("theirs", "feature\n")])
def test_the_command_starts_from_the_side_the_target_is_on(
    tmp_path: Path, side: Literal["ours", "theirs"], taken: str
) -> None:
    repo = repo_in_conflict(tmp_path, {"a.lock": ("main\n", "feature\n")})
    seen = tmp_path / "seen"

    assert run(repo, {"*.lock": f"cp a.lock {seen}"}, side) is True

    assert seen.read_text() == taken


def test_a_glob_reaches_a_directory_only_with_a_double_star(tmp_path: Path) -> None:
    repo = repo_in_conflict(tmp_path, {"a.lock": ("m\n", "f\n")})

    assert run(repo, {"*/a.lock": "true"}) is False
    assert "<<<<<<<" in (repo / "a.lock").read_text()


def test_a_merge_with_nothing_unmerged_has_nothing_to_rebuild(tmp_path: Path) -> None:
    repo = repo_in_conflict(tmp_path, {"a.lock": ("m\n", "f\n")})
    git(repo, "merge", "--abort")

    assert run(repo, {"*.lock": "true"}) is False


def test_a_side_missing_the_file_leaves_the_conflict(tmp_path: Path) -> None:
    repo = repo_in_conflict(tmp_path, {"a.lock": ("", "f\n")})
    ran = tmp_path / "ran"

    assert run(repo, {"a.lock": f"touch {ran}"}) is False

    assert not ran.exists()
    assert "a.lock" in git(repo, "diff", "--name-only", "--diff-filter=U")


def test_a_command_past_the_timeout_leaves_the_conflict(tmp_path: Path) -> None:
    repo = repo_in_conflict(tmp_path, {"a.lock": ("m\n", "f\n")})

    assert generated.rebuild(
        repo, {"a.lock": f"{sys.executable} -c 'import time; time.sleep(30)'"}, "ours", 1, [],
        repo / "log",
    ) is False  # fmt: skip

    assert "<<<<<<<" in (repo / "a.lock").read_text()


runner = CliRunner()


def tm(root: Path, *args: str) -> tuple[int, str]:
    res = runner.invoke(app, [*args, "-C", str(root)])
    return res.exit_code, res.output


def test_config_set_stores_the_generated_mapping_and_unset_drops_it(estate: Path) -> None:
    value = '{"uv.lock": "uv lock", "**/*.snap": "make snaps"}'

    assert tm(estate, "config", "set", "repos.dados.generated", value)[0] == 0

    stored = {"uv.lock": "uv lock", "**/*.snap": "make snaps"}
    assert ConfigStore(estate).resolve("repos.dados.generated").value == stored
    assert ConfigStore(estate).read()["repos"]["dados"]["generated"] == stored
    assert tm(estate, "config", "unset", "repos.dados.generated")[0] == 0
    assert "generated" not in ConfigStore(estate).read().get("repos", {}).get("dados", {})


@pytest.mark.parametrize("value", ['{"": "make"}', '{"uv.lock": " "}', "uv.lock"])
def test_config_set_refuses_a_generated_entry_without_a_glob_and_a_command(
    estate: Path, value: str
) -> None:
    before = ConfigStore(estate).path.read_bytes()

    code, _ = tm(estate, "config", "set", "repos.dados.generated", value)

    assert code != 0
    assert ConfigStore(estate).path.read_bytes() == before
