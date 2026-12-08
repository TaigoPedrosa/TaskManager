import os
import signal
import subprocess
from pathlib import Path

import pytest
from lifecycle_estate import add, gated
from support.clock import FakeClock
from test_claims_codegraph import FakeCodegraph, install_codegraph, make_estate

from taskmanager.core.status import Action
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims import codegraph as codegraph_helpers
from taskmanager.engine.config import ConfigError, ConfigStore, Gate, RepoConfig
from taskmanager.engine.verification import run_in_group


@pytest.fixture
def codegraph(clock: FakeClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeCodegraph:
    clock.into(
        "taskmanager.engine.claims.core",
        "taskmanager.engine.claims.sweep",
        "taskmanager.engine.claims.codegraph",
    )
    return install_codegraph(clock, monkeypatch, tmp_path)


def claimed(estate: Path, **repo: object) -> tuple[Claims, list[str]]:
    api = RepoConfig(
        push=True, gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")}, **repo
    )  # type: ignore[arg-type]
    claims = make_estate(estate, config=gated("api").model_copy(update={"repos": {"api": api}}))
    add(claims, "T1", files=["src/a.py"])
    started = claims.start("T1", "agent-1", "s1", worktree_dir=claims.root / "api" / ".wt")
    assert started.action == Action.IMPLEMENT
    assert claims.runtime.get_lease("T1") is not None
    return claims, started.codegraph


def test_the_codegraph_key_is_accepted_per_repository_and_a_non_boolean_is_refused(
    estate: Path,
) -> None:
    store = ConfigStore(estate)

    store.set("repos.api.codegraph", "false")

    assert store.project().repo("api").codegraph is False
    assert store.project().repo("web").codegraph is True
    with pytest.raises(ConfigError):
        store.set("repos.api.codegraph", "sometimes")


def test_a_repository_with_codegraph_false_is_claimed_without_one_codegraph_call(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    _, lines = claimed(estate, codegraph=False)

    assert lines == []
    assert codegraph.calls == []


def test_a_claim_whose_codegraph_blocks_returns_granted_inside_one_budget(
    clock: FakeClock, codegraph: FakeCodegraph, estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codegraph.answers["blocks"] = "init"
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_BUDGET", 1)
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_INIT_TIMEOUT", 600)
    began = clock.monotonic()

    _, lines = claimed(estate)

    assert lines == ["unavailable (init timed out after 1 s)"]
    assert clock.monotonic() - began == 1


def test_the_budget_is_one_deadline_across_init_and_sync_not_a_timeout_per_call(
    clock: FakeClock, codegraph: FakeCodegraph, estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codegraph.answers.update(blocks="sync", init_seconds=1)
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_BUDGET", 3)
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_TIMEOUT", 600)
    began = clock.monotonic()

    _, lines = claimed(estate)

    assert lines == ["unavailable (sync timed out after 2 s)"]
    assert clock.monotonic() - began == 3


def test_run_in_group_kills_the_whole_group_on_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    # The child holds none of the pipes, so only a kill of the group ends it.
    script = f"sleep 60 >/dev/null 2>&1 & echo $! > {pid_file}; wait"

    with pytest.raises(subprocess.TimeoutExpired):
        run_in_group(["sh", "-c", script], 0.5)

    assert pid_file.exists(), "the shell never started its child"
    pid = int(pid_file.read_text())
    try:
        for _ in range(100_000):
            if not alive(pid):
                break
        assert not alive(pid), "the child outlived the kill of its group"
    finally:
        if alive(pid):
            os.kill(pid, signal.SIGKILL)


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False
