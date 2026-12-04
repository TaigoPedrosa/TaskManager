"""Deletes the folders a worktree drop renamed aside, in a process of its own so that an
interrupted `tm` never leaves one half-deleted at a path git may be asked to cut again."""

import errno
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

_log = logging.getLogger(__name__)

_TRASH = re.compile(r"\..+\.trash-[0-9a-f]{12}")


def trash_path(path: Path) -> Path:
    return path.parent / f".{path.name}.trash-{uuid.uuid4().hex[:12]}"


def is_trash(name: str) -> bool:
    return _TRASH.fullmatch(name) is not None


def _make_writable(path: Path) -> None:
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRUSR)


def _onexc(function: Callable[[str], object], path: str, exc: BaseException) -> None:
    if isinstance(exc, FileNotFoundError):
        return
    if isinstance(exc, PermissionError):
        # A directory git or a build left read-only: unlocking it and its parent lets the one
        # retry through.
        try:
            for folder in (Path(path), Path(path).parent):
                if folder.is_dir() and not folder.is_symlink():
                    _make_writable(folder)
            function(path)
        except FileNotFoundError:
            pass
        except OSError as again:
            _log.warning("could not delete %s: %s", path, again)
        return
    _log.warning("could not delete %s: %s", path, exc)


def reap(parent: Path, *, rmdir_parent: bool) -> None:
    try:
        entries = sorted(parent.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        if is_trash(entry.name):
            shutil.rmtree(entry, onexc=_onexc)
    if rmdir_parent:
        try:
            os.rmdir(parent)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.ENOENT):
                raise


def spawn_reaper(parent: Path, rmdir_parent: bool) -> subprocess.Popen[bytes]:
    command = [sys.executable, "-m", "taskmanager.engine.reap", str(parent)]
    if rmdir_parent:
        command.append("--rmdir-parent")
    return subprocess.Popen(
        command,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


if __name__ == "__main__":
    reap(Path(sys.argv[1]), rmdir_parent="--rmdir-parent" in sys.argv[2:])
