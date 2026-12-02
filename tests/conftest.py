"""Hermetic terminal and estate for the suite.

`rich` and Typer read the colour variables when they are first imported or their console is
first built, so they are settled here, before anything imports them: a caller's `FORCE_COLOR`, or
the `GITHUB_ACTIONS` every CI run sets, would otherwise split `Imported Plan 1` and every usage
line with escape codes and turn every plain-text assertion on rich output red.
"""

import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

for name in ("FORCE_COLOR", "GITHUB_ACTIONS", "PY_COLORS"):
    os.environ.pop(name, None)
os.environ["NO_COLOR"] = "1"
os.environ["COLUMNS"] = "200"
# CI has no git identity: with the owner's global config, or one git derives from the hostname, a
# test that commits without its own `user.email` passes here and exits 128 there.
os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
os.environ["GIT_CONFIG_COUNT"] = "1"
os.environ["GIT_CONFIG_KEY_0"] = "user.useConfigOnly"
os.environ["GIT_CONFIG_VALUE_0"] = "true"


@pytest.fixture(autouse=True)
def _no_estate_outside_the_test(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tm call that names no root must never open the estate of the checkout the suite runs
    from: from a worktree, the root lookup follows git's common dir to the primary checkout and
    its live `.taskmanager`. Each test starts pinned to an empty directory and standing in it,
    with git's repository search stopped at the temp tree, so a call that forgets `-C` fails
    with "no .taskmanager" instead even when `--basetemp` sits inside a repository."""
    empty = tmp_path_factory.mktemp("no-estate")
    monkeypatch.setenv("TM_ROOT", str(empty))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path_factory.getbasetemp().resolve()))
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(empty)


@pytest.fixture(autouse=True)
def _no_codegraph_but_the_tests_own(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tm runs codegraph only once `shutil.which` finds it, so a codegraph installed on the
    machine would make a test slower, and its output, depend on that machine. Each test sees
    `codegraph` on PATH only where the test put one itself, under its temp tree."""
    own = tmp_path_factory.getbasetemp().resolve()
    which = shutil.which

    def tests_own_codegraph(
        cmd: str, mode: int = os.F_OK | os.X_OK, path: str | None = None
    ) -> str | None:
        found = which(cmd, mode, path)
        if found is None or os.path.basename(cmd) != "codegraph":
            return found
        return found if Path(found).resolve().is_relative_to(own) else None

    monkeypatch.setattr(shutil, "which", tests_own_codegraph)


def _seeded(tmp_path_factory: pytest.TempPathFactory, variant: str) -> Path:
    import importlib.util

    script = Path(__file__).parent / "web" / "seed_estate.py"
    spec = importlib.util.spec_from_file_location("seed_estate", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path_factory.mktemp(f"seeded-{variant}")
    module.seed(root, variant)
    return root


@pytest.fixture(scope="session")
def seeded_full_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The `full` seeded estate, built once per worker. A test that writes copies it first."""
    return _seeded(tmp_path_factory, "full")


@pytest.fixture(scope="session")
def seeded_overflow_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _seeded(tmp_path_factory, "overflow")


@pytest.fixture(scope="session")
def copy_of(tmp_path_factory: pytest.TempPathFactory) -> Callable[[Path], Path]:
    def copy(root: Path) -> Path:
        target = tmp_path_factory.mktemp("copy") / "root"
        shutil.copytree(root, target, symlinks=True)
        return target

    return copy
