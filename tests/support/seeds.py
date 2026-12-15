"""Each variant of `tests/web/seed_estate.py`, built once per run and shared by pytest and node.

    uv run python tests/support/seeds.py <empty|full|overflow|waitcycle|released>

prints the path of the variant's `seed.json`, building the variant first when it is not there.
A variant lives in `$TM_SEED_CACHE/<hash>/<variant>/` as `estate/`, `seed.json` and `root`, the
absolute path the build baked into the estate. Nothing reads or writes the shared estate but
`relocated_copy`, whose copy a test owns.
"""

import fcntl
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import pytest

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from support.durations import shared

TESTS = Path(__file__).resolve().parents[1]
SEED_SCRIPT = TESTS / "web" / "seed_estate.py"
VARIANTS = ("empty", "full", "overflow", "waitcycle", "released")
SCRATCH_PREFIX = "tm-seed-"

Build = Callable[[str, Path], str]


@cache
def source_hash() -> str:
    digest = hashlib.sha256()
    src = TESTS.parent / "src"
    sources = [SEED_SCRIPT, *sorted(p for p in src.rglob("*") if p.is_file() and p.suffix == ".py")]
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
        done = subprocess.run(
            [sys.executable, str(SEED_SCRIPT), variant, "--root", str(built)],
            check=True,
            capture_output=True,
            text=True,
        )
        checkpoint(built)
        old, new = str(built.resolve()), str(estate.resolve())
        estate.rmdir()
        relocate(built, estate, old)
        return done.stdout.replace(old, new)
    finally:
        shutil.rmtree(built, ignore_errors=True)


def checkpoint(root: Path) -> None:
    """Folds every database's write-ahead log into the file, which is all a copy takes."""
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
            (staging / "seed.json").write_text(build(variant, estate))
            (staging / "root").write_text(str(estate.resolve()))
            staging.rename(dest)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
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
    shutil.copytree(source, dest, symlinks=True, ignore=shutil.ignore_patterns("*-wal", "*-shm"))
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
    variant = sys.argv[1] if len(sys.argv) == 2 else ""
    if variant not in VARIANTS:
        sys.exit(f"usage: seeds.py <{'|'.join(VARIANTS)}>")
    sys.stdout.write(f"{variant_dir(variant) / 'seed.json'}\n")


if __name__ == "__main__":
    main()
