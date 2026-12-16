import hashlib
import importlib.util
import multiprocessing
import sqlite3
import subprocess
import sys
import time
import types
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from lifecycle_estate import make_estate
from support import seeds
from support.clock import FakeClock
from support.procs import naming
from support.proofs import prove_estate
from support.repos import Repo, copy_repo, git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ConfigStore, Gate
from taskmanager.engine.git import drop_worktree
from taskmanager.engine.reap import is_trash

pytest_plugins = ["pytester"]

TESTS = Path(__file__).resolve().parents[1]
CONFTEST = TESTS / "conftest.py"


def digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def tm(root: Path, *args: str) -> str:
    done = CliRunner().invoke(app, [*args, "-C", str(root)])
    assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    return done.output


def test_a_test_writing_into_its_estate_leaves_the_session_template_untouched(
    estate: Path, estate_template: Path
) -> None:
    before = digest(estate_template)

    tm(estate, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    DatabaseManager(estate / ".taskmanager").close()

    assert digest(estate_template) == before
    assert digest(estate) != before


def test_a_test_writing_into_its_origin_repo_leaves_the_session_template_untouched(
    origin_repo: Repo, tmp_path: Path
) -> None:
    template = copy_repo(tmp_path / "t-origin.git", tmp_path / "t-clone")
    other = copy_repo(tmp_path / "o2.git", tmp_path / "c2")
    before = (digest(tmp_path / "t-origin.git"), digest(template))

    (origin_repo.clone / "new.txt").write_text("x\n")
    git(origin_repo.clone, "add", "-A")
    git(origin_repo.clone, "commit", "-q", "-m", "more")
    git(origin_repo.clone, "push", "-q", "origin", "HEAD:main")

    assert git(origin_repo.clone, "config", "remote.origin.url") == str(origin_repo.origin)
    assert git(other, "ls-remote", "origin", "refs/heads/main").split()[0] == git(
        other, "rev-parse", "HEAD"
    )
    assert git(origin_repo.origin, "log", "--format=%s", "main").splitlines() == ["more", "init"]
    assert git(other, "log", "--format=%s").splitlines() == ["init"]
    assert (digest(tmp_path / "t-origin.git"), digest(template)) == before


def gates_of(root: Path) -> list[Gate]:
    return [g for repo in ConfigStore(root).project().repos.values() for g in repo.gates.values()]


def test_the_gate_of_each_estate_the_harness_builds_names_its_failures(
    estate: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "seed")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "seed@example.com")
    claims = make_estate(tmp_path_factory.mktemp("lc"))
    spec = importlib.util.spec_from_file_location("seed_estate", TESTS / "web" / "seed_estate.py")
    assert spec and spec.loader
    seed_estate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_estate)
    seeded = tmp_path / "seeded"
    seeded.mkdir()
    seed_estate.base(seed_estate.Seed(seeded))

    for root in (estate, claims.root, seeded):
        gates = gates_of(root)
        assert gates, root
        assert all(g.failing_pattern for g in gates), root


def test_a_memory_estate_is_a_database_manager_over_its_own_copy(
    memory_estate: DatabaseManager, estate: Path
) -> None:
    assert memory_estate.taskmanager_dir == estate / ".taskmanager"
    assert memory_estate.state_db.exists()


def test_the_clock_moves_only_when_advanced_and_replaces_time_in_the_modules_named(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = types.ModuleType("clocked")
    module.time = time  # type: ignore[attr-defined]
    module.datetime = datetime  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "clocked", module)
    clock.into("clocked")
    start = module.datetime.now(UTC)
    mark = module.time.monotonic()

    module.time.sleep(90)
    clock.advance(30)

    assert module.datetime.now(UTC) == start.replace(minute=2)
    assert module.time.monotonic() - mark == 120
    assert time.monotonic() != module.time.monotonic()
    assert clock.now(UTC) == module.datetime.now(UTC)


def test_two_processes_asking_for_one_variant_build_it_once(tmp_path: Path) -> None:
    builds = tmp_path / "builds"

    def build(variant: str, estate: Path) -> str:
        with builds.open("a") as out:
            out.write(f"{variant}\n")
        (estate / "marker").write_text("built")
        end = time.perf_counter() + 0.3
        while time.perf_counter() < end:
            pass
        return "{}"

    def ask(sink: multiprocessing.Queue[str]) -> None:
        sink.put(str(seeds.variant_dir("empty", tmp_path / "cache", build)))

    context = multiprocessing.get_context("fork")
    sink: multiprocessing.Queue[str] = context.Queue()
    procs = [context.Process(target=ask, args=(sink,)) for _ in range(2)]
    for proc in procs:
        proc.start()
    got = {sink.get(timeout=30) for _ in procs}
    for proc in procs:
        proc.join(timeout=30)
        assert proc.exitcode == 0

    assert builds.read_text().splitlines() == ["empty"]
    assert len(got) == 1
    assert (Path(got.pop()) / "estate" / "marker").read_text() == "built"


def test_a_failed_build_leaves_no_directory_for_the_variant(tmp_path: Path) -> None:
    def broken(variant: str, estate: Path) -> str:
        (estate / "half").write_text("x")
        raise RuntimeError("seed failed")

    with pytest.raises(RuntimeError, match="seed failed"):
        seeds.variant_dir("full", tmp_path, broken)

    assert [p for p in (tmp_path / seeds.source_hash()).iterdir() if p.is_dir()] == []


def shared_estate(root: Path) -> Path:
    """An estate with a clone `core`, a worktree_dir inside it and one claimed task."""
    for name in ("core",):
        copy_repo(root / f"{name}.git", root / name)
    tm(root, "config", "set", "worktree_dir", str(root / "worktrees"))
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    for slug in ("a", "b"):
        tm(root, "task", "add", slug, "--plan", "S1-P1", "--slug", slug, "--repo", "core")
    prove_estate(root)
    tm(root, "task", "start", "S1-P1-a", "--agent", "x", "--session", "s")
    return root


def test_a_relocated_copy_names_the_shared_root_nowhere_after_a_claim_and_a_sweep(
    estate: Path, tmp_path: Path
) -> None:
    shared = shared_estate(estate)
    old = str(shared.resolve())
    assert seeds.holders(shared, old)
    seeds.checkpoint(shared)

    copy = seeds.relocate(shared, tmp_path / "copy", old)
    tm(copy, "task", "start", "S1-P1-b", "--agent", "y", "--session", "s")
    with closing(Claims.open(copy)) as claims:
        claims.sweep()

    assert seeds.holders(copy, old) == []
    with closing(sqlite3.connect(copy / ".taskmanager" / "state.db")) as conn:
        paths = [r[0] for r in conn.execute("SELECT worktree_path FROM leases ORDER BY task_id")]
    assert paths and all(p.startswith(str(copy)) for p in paths)
    assert git(copy / "core", "worktree", "list").count(str(copy)) == len(paths) + 1


def test_a_value_left_unrewritten_fails_naming_it(estate: Path, tmp_path: Path) -> None:
    shared = shared_estate(estate)
    seeds.checkpoint(shared)

    with pytest.raises(AssertionError, match=r"still names"):
        seeds.relocate(shared, tmp_path / "estate-copy", "estate")


def test_the_junit_time_of_the_first_test_leaves_out_the_shared_fixture_it_built(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeconftest('pytest_plugins = ["support.durations"]')
    pytester.makepyfile(
        """
        import time
        import pytest

        @pytest.fixture(scope="module")
        def built():
            end = time.perf_counter() + 0.4
            while time.perf_counter() < end:
                pass

        def test_first(built):
            pass

        def test_second(built):
            pass
        """
    )

    result = pytester.runpytest("--junitxml=out.xml", "-p", "no:cacheprovider")

    result.assert_outcomes(passed=2)
    times = {
        case.get("name"): float(case.get("time", "inf"))
        for case in ET.parse(pytester.path / "out.xml").getroot().iter("testcase")
    }
    assert times["test_first"] < 0.2
    assert times["test_second"] < 0.2


def scale_run(pytester: pytest.Pytester, *flags: str) -> pytest.RunResult:
    pytester.makeconftest(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('c', {str(CONFTEST)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "pytest_addoption = mod.pytest_addoption\n"
        "pytest_configure = mod.pytest_configure\n"
        "pytest_collection_modifyitems = mod.pytest_collection_modifyitems\n"
    )
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.scale
        def test_large():
            pass

        def test_small():
            pass
        """
    )
    return pytester.runpytest("-p", "no:cacheprovider", "--strict-markers", *flags)


def test_a_test_marked_scale_is_deselected_unless_scale_is_given(
    pytester: pytest.Pytester,
) -> None:
    scale_run(pytester).assert_outcomes(passed=1, deselected=1)


def test_scale_runs_the_tests_marked_scale(pytester: pytest.Pytester) -> None:
    scale_run(pytester, "--scale").assert_outcomes(passed=2)


def test_under_load_kills_the_busy_loops_already_started_when_a_later_one_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from support import under_load

    started: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        if started:
            raise OSError("no more processes")
        started.append(real_popen(*args, **kwargs))  # type: ignore[call-overload]
        return started[0]

    monkeypatch.setattr(under_load.subprocess, "Popen", popen)
    try:
        with pytest.raises(OSError, match="no more processes"):
            under_load.main([sys.executable, "-c", "pass"])
        assert started[0].poll() is not None
    finally:
        for process in started:
            process.kill()
            process.wait()


def test_under_load_returns_the_command_exit_code_and_leaves_no_busy_loop_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from support import under_load

    started: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        process = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        started.append(process)
        return process

    monkeypatch.setattr(under_load.subprocess, "Popen", popen)
    try:
        code = under_load.main([sys.executable, "-c", "raise SystemExit(3)"])
        assert code == 3
        assert len(started) >= 2
        assert all(process.poll() is not None for process in started)
    finally:
        for process in started:
            process.kill()
            process.wait()


def test_a_checkpoint_leaves_no_trash_and_no_reaper_under_its_root(tmp_path: Path) -> None:
    clone = copy_repo(tmp_path / "origin.git", tmp_path / "clone")
    root = tmp_path / "estate"
    worktree = root / "worktrees" / "land"
    worktree.parent.mkdir(parents=True)
    git(clone, "worktree", "add", "-q", "-b", "side", str(worktree))
    (worktree / "file").write_text("x")

    drop_worktree(clone, worktree, keep_work=False, alive=lambda _owner: False)
    seeds.checkpoint(root)

    assert [p for p in root.rglob("*") if is_trash(p.name)] == []
    assert [line for line in naming(root) if "taskmanager.engine.reap" in line] == []
