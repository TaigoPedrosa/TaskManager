import hashlib
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from support.repos import copy_repo, git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.cuts import CutOwner, cut_reason
from taskmanager.engine.doctor import Leftover, WorktreeReport, format_size, worktree_report
from taskmanager.engine.reap import trash_path


@pytest.fixture
def repo(estate: Path, tmp_path: Path) -> Path:
    return copy_repo(tmp_path / "origin.git", estate / "core")


@pytest.fixture
def wt(estate: Path) -> Path:
    path = estate / ".worktrees"
    path.mkdir()
    return path


def add_tree(repo: Path, path: Path, branch: str, lock: str | None = None) -> None:
    args = ["worktree", "add", "-q", "-b", branch, str(path)]
    if lock is not None:
        args += ["--lock", "--reason", lock]
    git(repo, *args)


def stray(path: Path) -> Path:
    path.mkdir(parents=True)
    for name in ("a", "b", "c"):
        (path / name).write_text(name * 5000)
    return path


def blocks(path: Path) -> int:
    total = os.lstat(path).st_blocks * 512
    for folder, dirs, files in os.walk(path):
        for name in (*dirs, *files):
            total += os.lstat(Path(folder) / name).st_blocks * 512
    return total


def test_doctor_lists_each_leftover_with_its_size_and_a_total(
    estate: Path, repo: Path, wt: Path
) -> None:
    add_tree(repo, wt / "LIVE", "live")
    loose = stray(wt / "stray")
    (wt / "EMPTY").mkdir()
    add_tree(repo, wt / "CONT" / "core", "cont")
    loose_child = stray(wt / "CONT" / "loose")
    trash = trash_path(wt / "gone")
    stray(trash)
    add_tree(repo, wt / "DEAD", "dead", lock=cut_reason(CutOwner("lease", "DEAD")))

    report = worktree_report(estate)

    assert report is not None
    found = {(item.kind, item.path): item for item in report.leftovers}
    assert set(found) == {
        ("unregistered", str(loose)),
        ("empty", str(wt / "EMPTY")),
        ("unregistered", str(loose_child)),
        ("trash", str(trash)),
        ("dead cut", str(wt / "DEAD")),
    }
    for (_, path), item in found.items():
        assert item.bytes == blocks(Path(path))
        assert not item.partial
    assert found["dead cut", str(wt / "DEAD")].reason == "tm cut lease DEAD"
    assert report.total_bytes == sum(item.bytes for item in report.leftovers)
    assert report.kept == []


def test_doctor_keeps_a_tree_locked_by_hand_or_by_a_live_owner(
    estate: Path, repo: Path, wt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_job = cut_reason(CutOwner("job", "J1"))
    live_lease = cut_reason(CutOwner("lease", "TOKEN"))
    add_tree(repo, wt / "hand", "hand", lock="mine")
    add_tree(repo, wt / "lease", "lease", lock=live_lease)
    add_tree(repo, wt / "job", "job", lock=live_job)
    with closing(sqlite3.connect(estate / ".taskmanager" / "state.db")) as conn, conn:
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, branch_name, action, token) "
            "VALUES ('T', 'a', 's', 'b', 'implement', 'TOKEN')"
        )
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, pid, heartbeat) "
            "VALUES ('J1', 'merge', 'T', 'core', 'main', 'running', 4242, '2026-01-01T00:00:00')"
        )
    monkeypatch.setattr("taskmanager.engine.cuts.job_process_alive", lambda _id, _pid: True)

    report = worktree_report(estate)

    assert report is not None
    assert report.leftovers == []
    assert report.total_bytes == 0
    assert {(item.path, item.reason) for item in report.kept} == {
        (str(wt / "hand"), "mine"),
        (str(wt / "lease"), live_lease),
        (str(wt / "job"), live_job),
    }


def test_doctor_keeps_a_tm_cut_when_state_db_holds_another_schema(
    estate: Path, repo: Path, wt: Path
) -> None:
    reason = cut_reason(CutOwner("lease", "DEAD"))
    add_tree(repo, wt / "cut", "cut", lock=reason)
    loose = stray(wt / "stray")
    db = estate / ".taskmanager" / "state.db"
    db.unlink()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE unrelated (x)")

    report = worktree_report(estate)

    assert report is not None
    assert [item.path for item in report.leftovers] == [str(loose)]
    assert [(item.path, item.reason) for item in report.kept] == [(str(wt / "cut"), reason)]


def listing(estate: Path, repo: Path, wt: Path) -> tuple[str, list[str], list[str]]:
    digest = hashlib.sha256((estate / ".taskmanager" / "state.db").read_bytes()).hexdigest()
    admin = sorted(
        f"{p.relative_to(repo)}:{p.read_text() if p.name == 'locked' else ''}"
        for p in (repo / ".git" / "worktrees").rglob("*")
        if p.is_dir() or p.name == "locked"
    )
    return digest, admin, sorted(str(p.relative_to(wt)) for p in wt.rglob("*"))


def test_doctor_changes_nothing_on_disk_or_in_the_estate(
    estate: Path, repo: Path, wt: Path
) -> None:
    stray(wt / "stray")
    (wt / "EMPTY").mkdir()
    stray(trash_path(wt / "gone"))
    add_tree(repo, wt / "DEAD", "dead", lock=cut_reason(CutOwner("lease", "DEAD")))
    add_tree(repo, wt / "hand", "hand", lock="mine")
    before = listing(estate, repo, wt)

    runner = CliRunner()
    shown = runner.invoke(app, ["doctor", "-C", str(estate)])
    refused = runner.invoke(app, ["doctor", "--fix", "-C", str(estate)])

    assert "worktree leftovers in" in shown.stdout
    assert refused.exit_code == 2
    assert listing(estate, repo, wt) == before


def test_doctor_reads_registrations_by_path_never_through_a_git_file(
    estate: Path, repo: Path, wt: Path
) -> None:
    add_tree(repo, wt / "dados", "first")
    git(repo, "worktree", "remove", "--force", str(wt / "dados"))
    first = stray(wt / "dados")
    (first / ".git").write_text(f"gitdir: {repo}/.git/worktrees/dados\n")
    add_tree(repo, wt / "other" / "dados", "second")
    assert (repo / ".git" / "worktrees" / "dados").is_dir()

    report = worktree_report(estate)

    assert report is not None
    assert [(item.kind, item.path) for item in report.leftovers] == [("unregistered", str(first))]


def test_doctor_reports_nothing_without_an_estate_or_without_git(
    tmp_path: Path, estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path / "bare")], check=True)
    assert worktree_report(tmp_path / "bare") is None
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    assert worktree_report(estate) is None


def test_format_size_counts_bytes_below_a_kibibyte_then_binary_units() -> None:
    assert format_size(1023) == "1023 B"
    assert format_size(1024) == "1.0 KiB"
    assert format_size(int(550.3 * 1024 * 1024)) == "550.3 MiB"


def test_format_size_stays_in_gibibytes_beyond_a_thousand_of_them() -> None:
    assert format_size(2048 * 1024**3) == "2048.0 GiB"


def test_a_report_without_leftovers_says_none_and_still_lists_what_is_kept() -> None:
    kept = Leftover("kept", "/w/live", 2048, "tm cut", False)
    report = WorktreeReport("/w", [], [kept])
    assert report.lines() == [
        "worktree leftovers in /w: none",
        "worktree kept: 2.0 KiB  /w/live  (locked: tm cut)",
    ]


def test_doctor_counts_the_folders_inside_a_leftover(estate: Path, wt: Path) -> None:
    loose = stray(wt / "stray")
    (loose / "deep").mkdir()
    (loose / "deep" / "f").write_text("f" * 5000)
    report = worktree_report(estate)
    assert report is not None
    assert [item.bytes for item in report.leftovers] == [blocks(loose)]
