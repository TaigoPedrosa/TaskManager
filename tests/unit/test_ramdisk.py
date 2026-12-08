import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from support import ramdisk
from support.ramdisk import point_tempdir_at, ram_tempdir


@pytest.fixture
def as_tmpfs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ramdisk, "_fstype", lambda path: "tmpfs")


def test_a_writable_tmpfs_directory_is_returned(tmp_path: Path, as_tmpfs: None) -> None:
    assert ram_tempdir(tmp_path, need=1) == tmp_path


def test_a_missing_path_is_refused(tmp_path: Path, as_tmpfs: None) -> None:
    assert ram_tempdir(tmp_path / "absent", need=1) is None


def test_a_directory_the_process_cannot_write_is_refused(
    tmp_path: Path, as_tmpfs: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "access", lambda path, mode: False)
    assert ram_tempdir(tmp_path, need=1) is None


def test_a_directory_off_tmpfs_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ramdisk, "_fstype", lambda path: "btrfs")
    assert ram_tempdir(tmp_path, need=1) is None


def test_a_tmpfs_with_less_than_the_need_free_is_refused(
    tmp_path: Path, as_tmpfs: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.statvfs(tmp_path)
    short = os.statvfs_result((*real[:4], 10, *real[5:]))
    monkeypatch.setattr(os, "statvfs", lambda path: short)
    assert ram_tempdir(tmp_path, need=real.f_frsize * 11) is None
    assert ram_tempdir(tmp_path, need=real.f_frsize * 10) == tmp_path


def test_the_filesystem_type_is_the_longest_mount_holding_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounts = tmp_path / "mounts"
    mounts.write_text(
        f"rootfs / ext4 rw 0 0\nshm {tmp_path} tmpfs rw 0 0\nodd {tmp_path}x btrfs rw 0 0\n"
    )
    real_read = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **k: real_read(mounts if str(self) == "/proc/mounts" else self, *a, **k),
    )
    assert ramdisk._fstype(tmp_path / "sub") == "tmpfs"
    assert ramdisk._fstype(Path("/")) == "ext4"


def test_the_filesystem_type_is_unknown_without_a_mount_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Path, *args: object, **kwargs: object) -> str:
        raise OSError

    monkeypatch.setattr(Path, "read_text", refuse)
    assert ramdisk._fstype(tmp_path) is None


def test_pointing_at_a_path_moves_every_temp_path_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setenv("TMPDIR", "/unset")
    point_tempdir_at(tmp_path)
    assert tempfile.gettempdir() == str(tmp_path)
    shown = subprocess.run(
        [sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert shown.stdout.strip() == str(tmp_path)


def test_pointing_at_nothing_leaves_the_callers_temp_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", "/elsewhere")
    monkeypatch.setenv("TMPDIR", "/elsewhere")
    point_tempdir_at(None)
    assert (tempfile.tempdir, os.environ["TMPDIR"]) == ("/elsewhere", "/elsewhere")


def test_the_suites_temp_tree_is_on_the_ram_disk_the_host_has(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    chosen = ram_tempdir()
    if chosen is None:
        assert not str(tmp_path).startswith("/dev/shm/")
        return
    root = chosen.resolve()
    assert os.environ["TMPDIR"] == str(chosen)
    assert tmp_path.resolve().is_relative_to(root)
    assert tmp_path_factory.getbasetemp().resolve().is_relative_to(root)
    shown = subprocess.run(
        [sys.executable, "-c", "import os; print(os.environ['TMPDIR'])"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert shown.stdout.strip() == str(chosen)
