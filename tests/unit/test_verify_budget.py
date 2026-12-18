import itertools
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from lifecycle_estate import add, branch_at, gated, make_estate
from support.clock import FakeClock
from support.repos import copy_repo, git

from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import Merge
from taskmanager.engine.config import ConfigError, ConfigStore
from taskmanager.engine.verification import VerificationEngine, VerificationResult, _Pool

BUDGET = 300

# Marks itself started and how many rows run beside it, tells the test it is up on a pipe of its
# own, then waits for the test to let it end.
ROW = (
    "mkdir run.{n} && ls -d run.* | wc -l > seen.{n} && echo {n} > ready.{n} && "
    "read _ < go.{n}; rmdir run.{n}"
)

# Stands in for the codegraph CLI: `init` marks a directory indexed, and `query` logs its start,
# tells the test it is up, waits for the test to let it end, then logs its end.
CODEGRAPH = """#!/bin/sh
if [ "$1" = init ]; then
  for arg; do dir=$arg; done
  mkdir -p "$dir/.codegraph"
  exit 0
fi
echo start >> "$CODEGRAPH_LOG"
echo q > "$CODEGRAPH_READY"
read _ < "$CODEGRAPH_GO"
echo end >> "$CODEGRAPH_LOG"
"""


def command(row: str, n: int = 0) -> NodeVerification:
    return NodeVerification(
        node_id="T",
        verification_type=VerificationType.TEST_COMMAND,
        target_path=f"row-{n}",
        expected_pattern=row,
    )


def started(ready: Path) -> str:
    """The next line a row writes to `ready`; blocks until one does."""
    with ready.open() as fifo:
        return fifo.readline().strip()


def release(go: Path) -> None:
    """Lets the row waiting on `go` end; blocks until one waits."""
    with go.open("w") as fifo:
        fifo.write("go\n")


def in_thread(
    call: Callable[[], list[VerificationResult]],
) -> tuple[threading.Thread, list[list[VerificationResult]]]:
    out: list[list[VerificationResult]] = []
    thread = threading.Thread(target=lambda: out.append(call()))
    thread.start()
    return thread, out


def test_rows_run_jobs_at_a_time_and_a_spent_budget_kills_the_running_and_skips_the_unstarted(
    estate: Path, clock: FakeClock
) -> None:
    for n in (1, 2, 3, 4):
        os.mkfifo(estate / f"go.{n}")
        os.mkfifo(estate / f"ready.{n}")
    rows = [command(ROW.format(n=n), n) for n in (1, 2, 3, 4)]
    engine = VerificationEngine(estate, clock=clock)

    thread, out = in_thread(lambda: engine.verify_all(rows, jobs=2, budget=BUDGET))
    assert [started(estate / f"ready.{n}") for n in (1, 2)] == ["1", "2"]
    release(estate / "go.1")
    assert started(estate / "ready.3") == "3"
    clock.advance(BUDGET)
    thread.join(timeout=30)

    assert not thread.is_alive()
    first, second, third, fourth = out[0]
    assert (first.passed, first.timed_out) == (True, False)
    for killed in (second, third):
        assert (killed.passed, killed.timed_out) == (False, True)
        assert killed.message == f"timed out: verification budget of {BUDGET} s spent"
    assert (fourth.passed, fourth.timed_out) == (False, True)
    assert fourth.message == f"not run: verification budget of {BUDGET} s spent"
    assert (fourth.started_at, fourth.seconds) == (None, None)
    for ran in (first, second, third):
        assert ran.started_at is not None
        assert ran.seconds is not None
    assert max(int((estate / f"seen.{n}").read_text()) for n in (1, 2, 3)) == 2
    assert not (estate / "seen.4").exists()


def test_results_come_back_in_row_order_with_each_rows_own_start_and_seconds(
    estate: Path,
) -> None:
    ticks = itertools.count(step=2.5)
    starts = iter(datetime(2030, 1, 1, 0, 0, n, tzinfo=UTC) for n in range(3))

    class Ticking:
        def monotonic(self) -> float:
            return next(ticks)

        def now(self) -> datetime:
            return next(starts)

    rows = [command(f"echo {n}", n) for n in (0, 1, 2)]

    done = VerificationEngine(estate, clock=Ticking()).verify_all(rows, jobs=1)

    assert [r.message for r in done] == ["0", "1", "2"]
    assert [r.seconds for r in done] == [2.5, 2.5, 2.5]
    assert [r.started_at for r in done] == [
        datetime(2030, 1, 1, 0, 0, n, tzinfo=UTC) for n in range(3)
    ]


def test_two_codegraph_rows_at_one_sha_run_one_after_the_other(
    estate: Path, tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = copy_repo(tmp_path / "app-origin.git", estate / "app")
    (app / ".codegraph").mkdir()
    (app / ".codegraph" / "codegraph.db").touch()
    git(app, "config", "core.excludesFile", os.devnull)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codegraph").write_text(CODEGRAPH)
    (bin_dir / "codegraph").chmod(0o755)
    log, ready, go = tmp_path / "log", tmp_path / "ready", tmp_path / "go"
    os.mkfifo(ready)
    os.mkfifo(go)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("CODEGRAPH_LOG", str(log))
    monkeypatch.setenv("CODEGRAPH_READY", str(ready))
    monkeypatch.setenv("CODEGRAPH_GO", str(go))
    rows = [
        NodeVerification(
            node_id="T",
            verification_type=VerificationType.CODEGRAPH_QUERY,
            target_path=f"q{n}",
            expected_pattern="x",
        )
        for n in (1, 2)
    ]
    engine = VerificationEngine(estate, clock=clock)
    sha = git(app, "rev-parse", "HEAD")

    thread, out = in_thread(
        lambda: engine.verify_all(rows, {"T": "app"}, ref=sha, jobs=2, budget=BUDGET)
    )
    for _ in rows:
        assert started(ready) == "q"
        release(go)
    thread.join(timeout=30)

    assert not thread.is_alive()
    assert log.read_text().split() == ["start", "end", "start", "end"]
    assert len(out[0]) == 2


def test_the_limits_default_and_refuse_what_their_bounds_forbid(estate: Path) -> None:
    store = ConfigStore(estate)

    assert [store.resolve(k).value for k in ("verify_timeout", "verify_jobs", "verify_budget")] == [
        60,
        2,
        BUDGET,
    ]
    for key, value in (("verify_timeout", "601"), ("verify_jobs", "9"), ("verify_jobs", "0")):
        with pytest.raises(ConfigError, match=key):
            store.set(key, value)
    with pytest.raises(ConfigError, match="verify_budget must not be below verify_timeout"):
        store.set("verify_budget", "59")
    with pytest.raises(ConfigError, match="verify_timeout must not exceed verify_budget"):
        store.set("verify_timeout", "301")


def test_a_restore_whose_settings_break_timeout_within_budget_writes_nothing(
    estate: Path,
) -> None:
    store = ConfigStore(estate)
    before = store.path.read_text() if store.path.exists() else None

    with pytest.raises(ConfigError, match="verify_timeout must not exceed verify_budget"):
        store.replace({"verify_timeout": 100, "verify_budget": 50})

    assert (store.path.read_text() if store.path.exists() else None) == before


def test_a_row_started_after_the_budget_was_spent_is_killed_at_once(estate: Path) -> None:
    pool = _Pool(BUDGET)
    pool.spend()

    row = VerificationEngine(estate)._run_test_command(command("sleep 30"), None, 60, pool)

    assert (row.passed, row.timed_out) == (False, True)
    assert row.message == f"timed out: verification budget of {BUDGET} s spent"


def test_a_row_that_raises_ends_the_run_with_its_error(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> VerificationResult:
        raise RuntimeError("row broke")

    engine = VerificationEngine(estate)
    monkeypatch.setattr(engine, "_run_test_command", broken)

    with pytest.raises(RuntimeError, match="row broke"):
        engine.verify_all([command("true")])


class SpentOnceFirstRowRan:
    """A clock that reads the whole budget as spent once the first row has left its marker."""

    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def monotonic(self) -> float:
        return 1000.0 + (BUDGET if self.marker.exists() else 0)

    def now(self) -> datetime:
        return datetime(2030, 1, 1, tzinfo=UTC)


def test_tm_verify_run_of_a_container_spends_one_budget_on_its_whole_set(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, config=gated("api").model_copy(update={"verify_jobs": 1}))
    add(claims, "P", NodeKind.PLAN)
    for task, row in (("P-a", f"touch {tmp_path / 'spent'}"), ("P-b", "true")):
        add(claims, task, parent="P", merge=Merge.PARENT, checks=False)
        claims.nodes.add_verification(
            NodeVerification(
                node_id=task,
                verification_type=VerificationType.TEST_COMMAND,
                target_path=task,
                expected_pattern=row,
            )
        )
        branch_at(tmp_path / "estate" / "api", f"tm/{task}")
    claims.ops.verification_engine.clock = SpentOnceFirstRowRan(tmp_path / "spent")

    first, second = claims.ops.verify_sets("P")

    assert (first.node_id, first.passed) == ("P-a", True)
    assert second.node_id == "P-b"
    assert [(r.passed, r.timed_out) for r in second.results] == [(False, True)]
    assert second.results[0].message == f"not run: verification budget of {BUDGET} s spent"
