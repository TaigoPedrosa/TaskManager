"""An estate a flow test starts from, built once per process by the test's own builder and copied
per test, so the `tm init`, the git clones and the nodes it holds are paid once."""

import atexit
import gc
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable, Generator
from pathlib import Path

import pytest
import typer.testing as typer_testing
import yaml
from support.durations import shared
from support.estates import init_estate
from support.proofs import prove_estate
from support.repos import copy_repo
from support.seeds import checkpoint
from typer import Typer
from typer.main import get_command
from typer.testing import CliRunner

from taskmanager.cli.main import app

_BUILT: dict[str, Path] = {}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _settle(root: Path) -> None:
    # A connection tm left open would checkpoint into the template when it is collected.
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()


def _scratch(name: str) -> Path:
    scratch = Path(tempfile.mkdtemp(prefix=f"tm-flow-{name}-"))
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    return scratch


def _repoint(root: Path) -> None:
    # A root that is itself a repository holds `.git`, which is no origin of a clone beside it.
    for origin in sorted(root.glob("?*.git")):
        clone = root / origin.name.removesuffix(".git")
        if (clone / ".git").exists():
            _git(clone, "remote", "set-url", "origin", str(origin))


def based(dest: Path) -> Path:
    """`dest` as a root `tm init` made, its gate declaring a `failing_pattern`, beside the clone
    `core` of an `origin/main`."""
    with shared():
        if "" not in _BUILT:
            root = _scratch("base") / "estate"
            init_estate(root)
            copy_repo(root / "core.git", root / "core")
            _settle(root)
            _BUILT[""] = root
        shutil.copytree(_BUILT[""], dest, symlinks=True, dirs_exist_ok=True)
        _repoint(dest)
    return dest


def copied(
    name: str,
    build: Callable[[Path], None],
    dest: Path,
    *,
    base: bool = True,
    prove: bool = True,
) -> Path:
    """`build(root)` runs once per process on a scratch root under `name`, which `base` starts
    as `based` makes it; `dest` is a copy of the result, each clone beside a `<clone>.git`
    origin pointing at the copied origin. Each task the build seeded in the root's own estate is
    proved as a planner leaves it, unless `prove` is off for a build whose estate tm must not
    open yet."""
    with shared():
        if name not in _BUILT:
            root = _scratch(name) / "estate"
            if base:
                based(root)
            else:
                root.mkdir()
            build(root)
            if prove and (root / ".taskmanager" / "state.db").exists():
                prove_estate(root)
            _settle(root)
            _BUILT[name] = root
        shutil.copytree(_BUILT[name], dest, symlinks=True, dirs_exist_ok=True)
        _repoint(dest)
    return dest


def initialised(dest: Path, *flags: str) -> Path:
    """`dest` as `tm init <flags>` leaves a root, with no repository and no gate."""

    def build(root: Path) -> None:
        done = CliRunner().invoke(app, ["init", *flags, "-C", str(root)])
        assert done.exit_code == 0, done.output

    return copied("init " + " ".join(flags), build, dest, base=False)


_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_COMMANDS: dict[int, object] = {}


def _command_of(app: Typer) -> object:
    if id(app) not in _COMMANDS:
        _COMMANDS[id(app)] = get_command(app)
    return _COMMANDS[id(app)]


@pytest.fixture(autouse=True)
def quick_tm(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Nothing here needs a database that survives a power cut, and each statement of a schema
    script is a transaction that syncs the disk: opening a database costs seconds with it. Typer
    also builds the whole command tree on every invoke, which dominates a call that reads one
    row: the tree is built once per app. Each call also reads config.yaml a few dozen times, which
    libyaml parses in a tenth of the time."""
    connect = sqlite3.connect

    def connect_unsynced(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = connect(*args, **kwargs)  # type: ignore[call-overload]
        conn.execute("PRAGMA synchronous = OFF")
        return conn  # type: ignore[no-any-return]

    monkeypatch.setattr(sqlite3, "connect", connect_unsynced)
    monkeypatch.setattr(typer_testing, "_get_command", _command_of)
    monkeypatch.setattr(yaml, "safe_load", lambda stream: yaml.load(stream, Loader=_LOADER))
    yield
