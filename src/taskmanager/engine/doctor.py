import json
import math
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

from taskmanager import __version__
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import gates, harnesses
from taskmanager.engine.config import ConfigStore, Gate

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
    cache = CacheRepository(DatabaseManager(estate)) if (estate / "cache.db").is_file() else None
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
