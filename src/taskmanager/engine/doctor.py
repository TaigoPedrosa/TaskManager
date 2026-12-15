import json
import math
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

import yaml

from taskmanager import __version__
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import gates, harnesses
from taskmanager.engine.config import ConfigStore, Gate, RepoConfig
from taskmanager.engine.cuts import cut_alive, parse_cut_reason
from taskmanager.engine.git import WorktreeEntry, worktree_entries
from taskmanager.engine.reap import is_trash

PYTHON_MIN: Final = (3, 14)
GIT_INSTALL: Final = "https://git-scm.com/downloads"
CODEGRAPH_INSTALL: Final = "npm install -g @colbymchenry/codegraph"
INSTALL: Final = (
    "curl -fsSL https://raw.githubusercontent.com/TaigoPedrosa/TaskManager/main/install.sh | bash"
)
PLUGIN: Final = "taskmanager@taskmanager"


@dataclass(frozen=True)
class Fact:
    name: str
    required: bool
    ok: bool
    found: str | None
    fix: str | None

    def line(self) -> str:
        if self.ok:
            return f"{self.name}: {self.found}"
        need = "required" if self.required else "recommended"
        return f"{self.name}: {self.found or 'missing'} ({need}) -> {self.fix}"


def _version(binary: str) -> str | None:
    """The last word of `<binary> --version`'s first line, its path when it prints none, or
    None when it is not on PATH."""
    path = shutil.which(binary)
    if path is None:
        return None
    try:
        res = subprocess.run(
            [path, "--version"], capture_output=True, text=True, check=False, timeout=10
        )
    except OSError, subprocess.SubprocessError:
        return path
    words = (res.stdout.strip().splitlines() or [""])[0].split()
    return words[-1] if words else path


def _tool(name: str, required: bool, fix: str) -> Fact:
    found = _version(name)
    return Fact(name, required, found is not None, found, None if found is not None else fix)


def _python() -> Fact:
    found = ".".join(str(part) for part in sys.version_info[:3])
    ok = sys.version_info[:2] >= PYTHON_MIN
    fix = f"Python {'.'.join(map(str, PYTHON_MIN))}+, which install.sh fetches: {INSTALL}"
    return Fact("python", True, ok, found, None if ok else fix)


def _plugin_version() -> str | None:
    claude = shutil.which("claude")
    if claude is None:
        return None
    try:
        res = subprocess.run(
            [claude, "plugin", "list", "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        listed = json.loads(res.stdout)
    except OSError, subprocess.SubprocessError, ValueError:
        return None
    if not isinstance(listed, list):
        return None
    versions = [p.get("version") for p in listed if isinstance(p, dict) and p.get("id") == PLUGIN]
    return next((str(v) for v in versions if v), None)


def _plugin() -> Fact:
    found = _plugin_version()
    if found is None:
        return Fact("plugin", False, False, None, INSTALL)
    if found != __version__:
        # Skills of one version read guides and verbs of another: tm and the plugin move together.
        return Fact("plugin", True, False, found, f"tm is {__version__}; reinstall both: {INSTALL}")
    return Fact("plugin", True, True, found, None)


def _repos(root: Path) -> list[str]:
    """The configured repositories cloned under the root; the root itself when none is
    configured, as a fresh `tm init` in a clone has it."""
    store = ConfigStore(root)
    named = [*store.resolve("repo_order").value, *store.resolve("repos").value] or ["."]
    return [r for r in dict.fromkeys(named) if (root / r / ".git").exists()]


def codegraph_index(repo: Path) -> Path:
    # codegraph counts a project as initialized only once this database exists; a `.codegraph/`
    # holding its committed `.gitignore` alone is not one.
    return repo / ".codegraph" / "codegraph.db"


def _index(root: Path, repo: str) -> Fact:
    index = root / repo / ".codegraph"
    ok = codegraph_index(root / repo).is_file()
    fix = f"codegraph init -y {root / repo}"
    return Fact(
        f"codegraph index ({repo})", False, ok, str(index) if ok else None, None if ok else fix
    )


def _codegraph(root: Path, git: bool) -> list[Fact]:
    # Reading the configured repositories validates their branch names with git.
    indexes = [_index(root, repo) for repo in _repos(root)] if git else []
    return [_tool("codegraph", False, CODEGRAPH_INSTALL), *indexes]


def _harnesses(root: Path, git: bool) -> list[Fact]:
    """Each harness CLI on PATH that no `harnesses.<name>` profile maps; claude-code's profile is
    built in."""
    if not git:
        # Reading the configuration validates the repositories' branch names with git.
        return []
    configured = ConfigStore(root).resolve("harnesses").value
    return [
        Fact(
            f"harness {name}",
            False,
            False,
            f"{harnesses.HARNESSES[name].binary} on PATH, no profile",
            fix,
        )
        for name in harnesses.HARNESSES
        if name != "claude-code" and name not in configured and harnesses.on_path(name)
        for fix in [f"tm harness models {name}"]
    ]


def _run_lines(node: Any) -> Iterator[str]:
    """Every `run:` value a workflow document holds, however deep."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "run" and isinstance(value, str):
                yield value
            else:
                yield from _run_lines(value)
    elif isinstance(node, list):
        for item in node:
            yield from _run_lines(item)


def _ci_runs(repo_dir: Path) -> list[str]:
    runs: list[str] = []
    for workflow in sorted((repo_dir / ".github" / "workflows").glob("*.yml")):
        try:
            runs += _run_lines(yaml.safe_load(workflow.read_text(encoding="utf-8")))
        except yaml.YAMLError, OSError:
            continue
    return runs


def _parity(root: Path, repo: str, gate: Gate) -> Fact | None:
    """Warns when CI never runs what the main gate runs: the first word of its command that is
    a path in the repository, the script both are meant to share."""
    repo_dir = root / repo
    try:
        words = shlex.split(gate.command)
    except ValueError:
        return None
    script = next(
        (w for w in words if not Path(w).is_absolute() and (repo_dir / w).is_file()), None
    )
    if script is None or any(script in line for line in _ci_runs(repo_dir)):
        return None
    return Fact(
        f"repos.{repo}.gates.main CI parity",
        False,
        False,
        f"no .github/workflows/*.yml run: line names {script}",
        f"run {script} in CI, as the gate does",
    )


def _gate_facts(root: Path, git: bool) -> list[Fact]:
    """Per gate: one that names no failing test, the latest green tip's seconds and tests
    against its budget, and the main gate's parity with CI. A repository with no gate has none."""
    if not git:
        # Reading the configuration validates the repositories' branch names with git.
        return []
    store = ConfigStore(root)
    repos = store.branches().repos
    estate = root / ".taskmanager"
    if not (estate / "cache.db").is_file():
        return _gate_facts_in(root, repos, None)
    with DatabaseManager(estate) as db:
        return _gate_facts_in(root, repos, CacheRepository(db))


def _gate_facts_in(
    root: Path, repos: dict[str, RepoConfig], cache: CacheRepository | None
) -> list[Fact]:
    found: list[Fact] = []
    for repo, config in repos.items():
        for name, gate in config.gates.items():
            key = f"repos.{repo}.gates.{name}"
            if not gate.names_failures():
                found.append(
                    Fact(
                        key,
                        False,
                        False,
                        "declares neither junit nor failing_pattern",
                        f'tm config set {key}.failing_pattern "<a pattern whose one group '
                        "captures a failing test's id>\"",
                    )
                )
            times = cache.latest_green_tip(repo, gates.template_hash(gate)) if cache else None
            if times is not None:
                ok = times.seconds <= gate.budget
                found.append(
                    Fact(
                        f"{key} time",
                        False,
                        ok,
                        f"{times.seconds:.1f} s, {times.tests_ran} tests against budget "
                        f"{gate.budget} s",
                        None
                        if ok
                        else f"cut the slowest tests, or tm config set {key}.budget "
                        f"{math.ceil(times.seconds)}",
                    )
                )
            if name == "main" and (parity := _parity(root, repo, gate)) is not None:
                found.append(parity)
    return found


def facts(root: Path) -> list[Fact]:
    git = _tool("git", True, GIT_INSTALL)
    return [
        git,
        _python(),
        _plugin(),
        *_codegraph(root, git.ok),
        *_harnesses(root, git.ok),
        *_gate_facts(root, git.ok),
    ]


def exit_code(found: list[Fact]) -> int:
    return 1 if any(f.required and not f.ok for f in found) else 0


@dataclass(frozen=True)
class Leftover:
    kind: str
    path: str
    bytes: int
    reason: str | None
    partial: bool


@dataclass(frozen=True)
class WorktreeReport:
    dir: str
    leftovers: list[Leftover]
    kept: list[Leftover]

    @property
    def total_bytes(self) -> int:
        return sum(item.bytes for item in self.leftovers)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dir": self.dir,
            "total_bytes": self.total_bytes,
            "leftovers": [asdict(item) for item in self.leftovers],
            "kept": [asdict(item) for item in self.kept],
        }

    def lines(self) -> list[str]:
        if not self.leftovers:
            lines = [f"worktree leftovers in {self.dir}: none"]
        else:
            total = format_size(self.total_bytes)
            lines = [f"worktree leftovers in {self.dir}: {len(self.leftovers)}, {total} in all"]
            for item in self.leftovers:
                reason = f"  ({item.reason})" if item.reason is not None else ""
                lines.append(f"  {item.kind}  {format_size(item.bytes)}  {item.path}{reason}")
        lines += [
            f"worktree kept: {format_size(item.bytes)}  {item.path}  (locked: {item.reason})"
            for item in self.kept
        ]
        return lines


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KiB", "MiB", "GiB"):
        value /= 1024
        if value < 1024:
            break
    return f"{value:.1f} {unit}"


def _tree_bytes(path: Path) -> tuple[int, bool]:
    """Disk blocks under `path` as `du` counts them, and whether part of it could not be read."""
    total, partial = 0, False
    pending = [path]
    try:
        total += os.lstat(path).st_blocks * 512
    except OSError:
        return 0, True
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as scan:
                for entry in scan:
                    try:
                        total += entry.stat(follow_symlinks=False).st_blocks * 512
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                    except OSError:
                        partial = True
        except OSError:
            partial = True
    return total, partial


def _owners(root: Path) -> tuple[set[str], dict[str, int | None]] | None:
    """The lease tokens and the RUNNING jobs' pids by id, read without migrating, sweeping or
    writing. None when state.db is unreadable or holds another schema: the report then cannot
    tell a dead owner from a live one."""
    path = root / ".taskmanager" / "state.db"
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            tokens = {row[0] for row in conn.execute("SELECT token FROM leases")}
            running = {
                row[0]: row[1]
                for row in conn.execute("SELECT id, pid FROM jobs WHERE state = 'running'")
            }
    except sqlite3.Error:
        return None
    return tokens, running


def _is_empty(path: Path) -> bool:
    try:
        with os.scandir(path) as scan:
            return next(scan, None) is None
    except OSError:
        return False


def worktree_report(root: Path) -> WorktreeReport | None:
    """What tm left under `worktree_dir`: the folders git does not register, the empty ones, the
    trash a drop renamed aside, and the cuts whose owner is gone; and the trees kept by a hand
    lock or a live owner. None with no estate or no git. Reads only."""
    if not (root / ".taskmanager" / "state.db").is_file() or shutil.which("git") is None:
        return None
    base = root / ConfigStore(root).resolve("worktree_dir").value
    registered: dict[Path, WorktreeEntry] = {}
    for repo in _repos(root):
        for entry in worktree_entries(root / repo):
            registered[entry.path] = entry
    owners = _owners(root)
    leftovers: list[Leftover] = []
    kept: list[Leftover] = []

    def record(into: list[Leftover], kind: str, path: Path, reason: str | None) -> None:
        size, partial = _tree_bytes(path)
        into.append(Leftover(kind, str(path), size, reason, partial))

    def classify(path: Path) -> None:
        if is_trash(path.name):
            record(leftovers, "trash", path, None)
            return
        entry = registered.get(path.resolve())
        if entry is not None:
            if entry.locked is None:
                return
            owner = parse_cut_reason(entry.locked)
            if owner is not None and owners is not None and not cut_alive(owner, *owners):
                record(leftovers, "dead cut", path, entry.locked)
            else:
                record(kept, "kept", path, entry.locked)
            return
        resolved = path.resolve()
        if any(resolved in other.parents for other in registered):
            walk(path)
        elif _is_empty(path):
            record(leftovers, "empty", path, None)
        else:
            record(leftovers, "unregistered", path, None)

    def walk(folder: Path) -> None:
        try:
            with os.scandir(folder) as scan:
                children = sorted(Path(e.path) for e in scan if e.is_dir(follow_symlinks=False))
        except OSError:
            return
        for child in children:
            classify(child)

    walk(base)
    return WorktreeReport(str(base), leftovers, kept)
