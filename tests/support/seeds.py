"""Each variant of `tests/web/seed_estate.py`, built once per run and shared by pytest and node.

    uv run python tests/support/seeds.py <empty|full|overflow|waitcycle|released>

prints the path of the variant's `seed.json`, building the variant first when it is not there.
A variant lives in `$TM_SEED_CACHE/<hash>/<variant>/`, `<hash>` digesting `src/`, the seed script
and every module of `tests/support/`, as `estate/`, `seed.json`, `root`, the
absolute path the build baked into the estate, and `cpu_seconds`, what that build cost. Nothing reads or writes the shared estate but
`relocated_copy`, whose copy a test owns.

    uv run python tests/support/seeds.py --recording <script>

prints the path of the JSON a `tests/web` recorder printed, recording first when it is not there.
It lives in `$TM_SEED_CACHE/<hash>/<script>-<key>.json`, `<key>` digesting the script and the
static bundle the frames name, beside `.cpu_seconds`, what the recorder cost, `.scratch`, the
scratch directory it ran in, and `.left`, the names that scratch still held when it ended.
"""

import fcntl
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import pytest

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from support.durations import cpu_seconds, shared
from support.procs import naming
from taskmanager.engine.reap import _onexc, is_trash

TESTS = Path(__file__).resolve().parents[1]
SEED_SCRIPT = TESTS / "web" / "seed_estate.py"
VARIANTS = ("empty", "full", "overflow", "waitcycle", "released")
SCRATCH_PREFIX = "tm-seed-"

STDERR_LINES = 40
REAPER_WAIT = 10
REAPER_POLL = 0.05

Build = Callable[[str, Path], str]
Record = Callable[[str, Path], str]
STATIC = TESTS.parent / "src" / "taskmanager" / "web" / "static"


@cache
def source_hash() -> str:
    digest = hashlib.sha256()
    src = TESTS.parent / "src"
    found = [*src.rglob("*.py"), *(TESTS / "support").glob("*.py"), SEED_SCRIPT]
    sources = sorted(p for p in found if p.is_file())
    for path in sources:
        digest.update(str(path.relative_to(TESTS.parent)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def cache_root() -> Path:
    given = os.environ.get("TM_SEED_CACHE")
    return Path(given).resolve() if given else Path(tempfile.gettempdir()) / "tm-seeds"


def scratch_dir() -> Path:
    shm = Path("/dev/shm")
    return Path(
        tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=shm if os.access(shm, os.W_OK) else None)
    )


def run_seed_estate(variant: str, estate: Path) -> str:
    """The `{estate, events, bodies}` document `seed_estate.py` prints, its estate built on tmpfs
    and moved to `estate`, where it names `estate`: a build's writes cost several times more on
    the disk the cache may live on."""
    built = scratch_dir()
    try:
        try:
            done = subprocess.run(
                [sys.executable, str(SEED_SCRIPT), variant, "--root", str(built)],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            tail = "\n".join(str(exc.stderr).splitlines()[-STDERR_LINES:])
            raise RuntimeError(
                f"the {variant} seed build exited {exc.returncode}:\n{tail}"
            ) from exc
        checkpoint(built)
        old, new = str(built.resolve()), str(estate.resolve())
        estate.rmdir()
        relocate(built, estate, old)
        (estate.parent / "scratch").write_text(str(built))
        return done.stdout.replace(old, new)
    finally:
        shutil.rmtree(built, ignore_errors=True)


def _delete_trash(root: Path) -> None:
    for here, folders, _ in os.walk(root):
        for name in [n for n in folders if is_trash(n)]:
            folders.remove(name)
            shutil.rmtree(Path(here) / name, onexc=_onexc)


def _reapers(root: Path) -> list[str]:
    return [line for line in naming(root) if "taskmanager.engine.reap" in line]


def checkpoint(root: Path) -> None:
    """Ends every deletion under `root` before a copy reads it, since a copy that meets a
    folder a reaper removes meanwhile fails; then folds every database's write-ahead log into
    the file, which is all a copy takes."""
    _delete_trash(root)
    deadline = time.monotonic() + REAPER_WAIT
    while alive := _reapers(root):
        if time.monotonic() > deadline:
            raise RuntimeError(f"a reaper under {root} outlived {REAPER_WAIT} s: {alive}")
        time.sleep(REAPER_POLL)
    for db in root.rglob("*.db"):
        if _is_database(db):
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()


@contextmanager
def _locked(path: Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def variant_dir(variant: str, root: Path | None = None, build: Build = run_seed_estate) -> Path:
    """The built variant, built now under the lock when no process has built it yet. The build
    is written beside its destination and renamed into place, so a failed one leaves nothing."""
    base = (root or cache_root()) / source_hash()
    dest = base / variant
    with shared(), _locked(base / f"{variant}.lock"):
        if (dest / "seed.json").exists():
            return dest
        staging = Path(tempfile.mkdtemp(prefix=f"{variant}.building-", dir=base))
        try:
            estate = staging / "estate"
            estate.mkdir()
            with cpu_seconds() as spent:
                seed = build(variant, estate)
            (staging / "seed.json").write_text(seed)
            (staging / "cpu_seconds").write_text(str(spent.seconds))
            (staging / "root").write_text(str(estate.resolve()))
            staging.rename(dest)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return dest


def recording_key(script: str) -> str:
    digest = hashlib.sha256()
    files = [TESTS / "web" / script, *sorted(p for p in STATIC.rglob("*") if p.is_file())]
    for path in files:
        digest.update(str(path.relative_to(TESTS.parent)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


RECORDER_TIMEOUT = 300


def run_recorder(script: str, scratch: Path) -> str:
    return subprocess.run(
        [sys.executable, str(TESTS / "web" / script)],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=RECORDER_TIMEOUT,
        env={**os.environ, "TM_SEED_SCRATCH": str(scratch)},
    ).stdout


def recording(script: str, root: Path | None = None, record: Record = run_recorder) -> Path:
    """The JSON `tests/web/<script>` prints, recorded now under the lock when no process has
    recorded it yet. It is written beside its destination and renamed into place, so a failed
    recording leaves nothing."""
    base = (root or cache_root()) / source_hash()
    name = f"{script}-{recording_key(script)}"
    dest = base / f"{name}.json"
    with shared(), _locked(base / f"{name}.lock"):
        if dest.exists():
            return dest
        scratch = scratch_dir()
        try:
            with cpu_seconds() as spent:
                out = record(script, scratch)
            left = sorted(p.name for p in scratch.iterdir())
            for suffix, text in (
                (".cpu_seconds", str(spent.seconds)),
                (".scratch", str(scratch)),
                (".left", "".join(f"{n}\n" for n in left)),
            ):
                (base / f"{name}{suffix}").write_text(text)
            staging = base / f"{name}.json.recording"
            staging.write_text(out)
            staging.rename(dest)
        except BaseException:
            for suffix in (".cpu_seconds", ".scratch", ".left", ".json.recording"):
                (base / f"{name}{suffix}").unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    return dest


def _is_database(path: Path) -> bool:
    """tm leaves text files named `*.db` where older versions kept databases."""
    with path.open("rb") as handle:
        return handle.read(16) == b"SQLite format 3\0"


def _text_columns(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    tables = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    names = [name for name, _ in tables if not name.startswith("sqlite_")]
    virtual = [name for name, sql in tables if sql and sql.upper().startswith("CREATE VIRTUAL")]
    found = []
    for name in names:
        if any(name == v or name.startswith(f"{v}_") for v in virtual):
            continue
        for _, column, kind, *_ in conn.execute(f'PRAGMA table_info("{name}")'):
            if not kind or any(t in kind.upper() for t in ("TEXT", "CHAR", "CLOB", "JSON")):
                found.append((name, column))
    return found


def _rewrite_db(path: Path, old: str, new: str) -> None:
    conn = sqlite3.connect(path)
    try:
        for table, column in _text_columns(conn):
            conn.execute(
                f'UPDATE "{table}" SET "{column}" = replace("{column}", ?, ?) '
                f'WHERE instr("{column}", ?) > 0',
                (old, new, old),
            )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def holders(root: Path, needle: str) -> list[str]:
    """Every file under `root` holding `needle`, and every text column of every database."""
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix == ".db" and _is_database(path):
            conn = sqlite3.connect(path)
            try:
                for table, column in _text_columns(conn):
                    hit = conn.execute(
                        f'SELECT 1 FROM "{table}" WHERE instr("{column}", ?) > 0 LIMIT 1',
                        (needle,),
                    ).fetchone()
                    if hit:
                        found.append(f"{path.relative_to(root)}:{table}.{column}")
            finally:
                conn.close()
        elif needle.encode() in path.read_bytes():
            found.append(str(path.relative_to(root)))
    return found


def relocate(source: Path, dest: Path, old: str) -> Path:
    """A copy of `source` at `dest` in which every absolute path under `old` names `dest`."""
    shutil.copytree(
        source, dest, symlinks=True, ignore=shutil.ignore_patterns("*-wal", "*-shm", ".*.trash-*")
    )
    new = str(dest.resolve())
    for path in dest.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix == ".db" and _is_database(path):
            _rewrite_db(path, old, new)
        else:
            data = path.read_bytes()
            if old.encode() in data:
                path.write_bytes(data.replace(old.encode(), new.encode()))
    left = holders(dest, old)
    assert not left, f"{left[0]} still names {old}"
    return dest


def relocated_copy(variant: str, dest: Path, root: Path | None = None) -> Path:
    built = variant_dir(variant, root)
    return relocate(built / "estate", dest, (built / "root").read_text())


@pytest.fixture(scope="session")
def seed_cache(tmp_path_factory: pytest.TempPathFactory) -> Generator[Path]:
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    patch = pytest.MonkeyPatch()
    patch.setenv("TM_SEED_CACHE", os.environ.get("TM_SEED_CACHE") or str(base / "seeds"))
    yield cache_root()
    patch.undo()


@pytest.fixture
def seeded_estate(seed_cache: Path, tmp_path: Path) -> Callable[[str], Path]:
    """A copy of a built variant the test owns, since tm's reads write too: discovery and the
    web's routes sweep expired leases and jobs."""
    return lambda variant: relocated_copy(variant, tmp_path / f"seed-{variant}", seed_cache)


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--recording":
        sys.stdout.write(f"{recording(sys.argv[2])}\n")
        return
    variant = sys.argv[1] if len(sys.argv) == 2 else ""
    if variant not in VARIANTS:
        sys.exit(f"usage: seeds.py <{'|'.join(VARIANTS)}>")
    sys.stdout.write(f"{variant_dir(variant) / 'seed.json'}\n")


if __name__ == "__main__":
    main()
