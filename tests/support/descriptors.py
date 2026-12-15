"""Fails a test that leaves a descriptor open under its `tmp_path`, and a worker's last test when
anything the worker opened under the run's base temp directory or a seed directory, or any pipe or
socket, is still open once every fixture is finalized. Does nothing where `/proc/self/fd` is
absent."""

import os
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import pytest

from support.seeds import SCRATCH_PREFIX, cache_root

FD_DIR = Path("/proc/self/fd")

Fds = dict[int, str]


@dataclass
class _State:
    worker: Fds | None = None
    tmp_path: str | None = None


_state = _State()


def open_descriptors() -> Fds:
    if not FD_DIR.is_dir():
        return {}
    found: Fds = {}
    for name in os.listdir(FD_DIR):
        try:
            target = os.readlink(FD_DIR / name)
        except OSError:
            continue
        # the directory handle listdir itself holds
        if not target.startswith("/proc/"):
            found[int(name)] = target.removesuffix(" (deleted)")
    return found


def _under(target: str, root: Path | str) -> bool:
    return target == str(root) or target.startswith(f"{root}/")


def _is_seed_path(target: str) -> bool:
    parts = Path(target).parts
    return _under(target, cache_root()) or any(p.startswith(SCRATCH_PREFIX) for p in parts[:-1])


def _is_pipe_or_socket(target: str) -> bool:
    return target.startswith(("pipe:", "socket:"))


def _new(now: Fds, before: Fds) -> Fds:
    return {fd: t for fd, t in now.items() if before.get(fd) != t}


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None]:
    snapshot = open_descriptors()
    if _state.worker is None:
        _state.worker = snapshot
    _state.tmp_path = None
    try:
        return (yield)
    finally:
        tmp = getattr(item, "funcargs", {}).get("tmp_path")
        _state.tmp_path = str(tmp.resolve()) if tmp is not None else None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    result = yield
    if _state.worker is None or not FD_DIR.is_dir():
        return result
    now = open_descriptors()
    tmp = _state.tmp_path
    leaked = {fd: t for fd, t in now.items() if tmp and _under(t, tmp)}
    if nextitem is None:
        base = item.config._tmp_path_factory.getbasetemp().resolve()  # type: ignore[attr-defined]
        leaked.update(
            {
                fd: t
                for fd, t in _new(now, _state.worker).items()
                if _under(t, base) or _is_seed_path(t) or _is_pipe_or_socket(t)
            }
        )
    if leaked:
        lines = "\n".join(f"  fd {fd}: {t}" for fd, t in sorted(leaked.items()))
        raise AssertionError(f"descriptors left open:\n{lines}")
    return result
