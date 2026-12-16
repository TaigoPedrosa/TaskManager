"""An approved container whose pre-merge sync conflicts, driven through the real CLI on a scratch
estate: the sync agent resolves the conflict on `tm/<spec>`, the one re-review reads that sync's
merge commit alone, and the merge after it ends the spec at DONE."""

import json
from pathlib import Path

import pytest

from integration.flow_estate import copied, quick_tm  # noqa: F401
from integration.test_merge_container_flow import (
    AGENT,
    PLAN,
    SPEC,
    TASK,
    build,
    commit_in,
    git,
    jobs_of,
    merge,
    move_main,
    ok,
    run_job,
    start,
)
from taskmanager.engine.merge import MergeJobs


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(MergeJobs, "_launch", lambda self, job: None)
    monkeypatch.setenv("GATE_LOG", str(tmp_path / "gate.log"))
    monkeypatch.setenv("ROW_LOG", str(tmp_path / "row.log"))
    return copied("merge-resync-flow", build, tmp_path / "estate")


def node(root: Path) -> dict[str, object]:
    got: dict[str, object] = json.loads(ok(root, "task", "get", SPEC, "--json").stdout)
    return got


def test_a_sync_resolved_after_the_approve_is_reviewed_once_and_then_merged(root: Path) -> None:
    step = start(root, TASK, "implement")
    commit_in(Path(step["worktree"]), "v1\n")
    ok(root, "task", "complete", TASK)
    merge(root, TASK)
    merge(root, PLAN)
    start(root, SPEC, "review")
    ok(root, "task", "review", SPEC, "--approve", "--clean")
    assert node(root)["next_action"] == "merge"

    move_main(root, "main\n", "a.py")
    held = start(root, SPEC, "blocked")
    assert run_job(root, held["job"]) == "needs_agent"
    handed = start(root, SPEC, "sync")
    worktree = Path(handed["worktree"])
    (worktree / "a.py").write_text("both\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "--no-edit")
    resolution = git(worktree, "rev-parse", "HEAD")
    ok(root, "job", "resume", held["job"], *AGENT, "--token", handed["token"])
    assert run_job(root, held["job"]) == "succeeded"

    assert node(root)["next_action"] == "review"
    assert node(root)["resync"] == {"core": [resolution]}
    review = start(root, SPEC, "review")
    assert review["ranges"] == {"core": [f"{resolution}^!"]}
    ok(root, "task", "review", SPEC, "--approve", "--clean")
    assert node(root)["next_action"] == "merge"
    assert node(root)["resync"] == {}

    job = merge(root, SPEC)
    assert node(root)["status"] == "DONE"
    assert [j["state"] for j in jobs_of(root, SPEC) if j["kind"] == "sync"] == ["succeeded"]
    assert [j["id"] for j in jobs_of(root, SPEC) if j["kind"] == "merge"] == [job]
    assert git(root / "core", "show", "main:a.py") == "both"
