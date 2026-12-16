"""Hermetic terminal and estate for the suite.

`rich` and Typer read the colour variables when they are first imported or their console is
first built, so they are settled here, before anything imports them: a caller's `FORCE_COLOR`, or
the `GITHUB_ACTIONS` every CI run sets, would otherwise split `Imported Plan 1` and every usage
line with escape codes and turn every plain-text assertion on rich output red.
"""

import gc
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from support.ramdisk import point_tempdir_at, ram_tempdir
from typer.testing import CliRunner

pytest_plugins = [
    "support.clock",
    "support.closing",
    "support.descriptors",
    "support.durations",
    "support.estates",
    "support.repos",
    "support.seeds",
]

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
point_tempdir_at(ram_tempdir())


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--scale", action="store_true", help="run the tests marked `scale`")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "scale: a scale property at its real size; needs --scale")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--scale"):
        return
    kept = [item for item in items if item.get_closest_marker("scale") is None]
    if len(kept) != len(items):
        config.hook.pytest_deselected(items=[i for i in items if i not in kept])
        items[:] = kept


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
def _no_codegraph_or_claude_but_the_tests_own(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tm runs codegraph and claude only once `shutil.which` finds them, so one installed on the
    machine would make a test slower, and its output, depend on that machine. Each test sees
    either on PATH only where the test put one itself, under its temp tree. A claude is judged
    by where PATH holds it, not where a link leads, since a test may link the machine's claude
    into its own bin directory."""
    own = tmp_path_factory.getbasetemp().resolve()
    which = shutil.which

    def tests_own(cmd: str, mode: int = os.F_OK | os.X_OK, path: str | None = None) -> str | None:
        found = which(cmd, mode, path)
        if found is None:
            return found
        name = os.path.basename(cmd)
        if name == "codegraph":
            return found if Path(found).resolve().is_relative_to(own) else None
        if name == "claude":
            return found if Path(found).absolute().is_relative_to(own) else None
        return found

    monkeypatch.setattr(shutil, "which", tests_own)


@pytest.fixture(scope="session")
def fresh_estate_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An estate exactly as `tm init` leaves it, made once per session."""
    from support.seeds import checkpoint

    from taskmanager.cli.main import app

    root = tmp_path_factory.mktemp("fresh-estate-template") / "estate"
    root.mkdir()
    done = CliRunner().invoke(app, ["init", "-C", str(root)])
    assert done.exit_code == 0, done.output
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return root


@pytest.fixture
def fresh_estate(fresh_estate_template: Path, tmp_path: Path) -> Path:
    """A private copy of the `tm init` estate under the test's `tmp_path`."""
    copy = tmp_path / "estate"
    shutil.copytree(fresh_estate_template, copy, symlinks=True)
    return copy


@pytest.fixture(scope="session")
def built_variant(seed_cache: Path) -> Callable[[str], Path]:
    """The shared build of a seeded variant, built by whichever worker asks first and read-only
    for everyone: a test that writes takes `seeded_copies`."""
    from support.seeds import variant_dir

    return lambda variant: variant_dir(variant, seed_cache)


@pytest.fixture(scope="module")
def seeded_copies(
    seed_cache: Path, tmp_path_factory: pytest.TempPathFactory
) -> Callable[[str], Path]:
    """A private copy of a built variant for the module, made when the module asks for it."""
    from support.seeds import relocated_copy

    return lambda variant: relocated_copy(
        variant, tmp_path_factory.mktemp(variant) / "estate", seed_cache
    )
