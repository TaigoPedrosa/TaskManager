"""Where the suite's temp tree lives: on tmpfs when the host has one, because every commit a test's
estate makes is an fsync in sqlite's WAL mode and a disk sync dominates the run."""

import os
import tempfile
from pathlib import Path

TMPFS_NEED = 1 << 30


def _fstype(path: Path) -> str | None:
    """The filesystem type of the longest mount point holding `path`, from /proc/mounts."""
    try:
        lines = Path("/proc/mounts").read_text().splitlines()
    except OSError:
        return None
    resolved = str(path.resolve())
    best, kind = "", None
    for line in lines:
        fields = line.split()
        if len(fields) < 3:
            continue
        mount = fields[1].replace("\\040", " ")
        inside = resolved == mount or resolved.startswith(mount.rstrip("/") + "/")
        if inside and len(mount) > len(best):
            best, kind = mount, fields[2]
    return kind


def ram_tempdir(candidate: Path = Path("/dev/shm"), need: int = TMPFS_NEED) -> Path | None:
    """`candidate` when it is a writable directory on a tmpfs with `need` bytes free, else None."""
    if not candidate.is_dir() or not os.access(candidate, os.W_OK | os.X_OK):
        return None
    if _fstype(candidate) != "tmpfs":
        return None
    stat = os.statvfs(candidate)
    if stat.f_bavail * stat.f_frsize < need:
        return None
    return candidate


def point_tempdir_at(path: Path | None) -> None:
    """Every temp path made after this call, in this process and in the ones it starts, is
    under `path`; None leaves `TMPDIR` and `tempfile.tempdir` as the caller set them."""
    if path is None:
        return
    os.environ["TMPDIR"] = str(path)
    tempfile.tempdir = str(path)
