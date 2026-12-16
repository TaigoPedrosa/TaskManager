"""A throwaway estate for engine tests: a `.taskmanager` beside git clones of bare origins.

Nothing here touches the network: every `origin` is a bare repository under the test's tmp_path.
"""

import gc
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from support.closing import closed_with_test
from support.owned import proved, worked  # noqa: F401
from support.proofs import checked, prove  # noqa: F401
from support.repos import copy_repo
from support.seeds import checkpoint, relocate

from taskmanager.core.enums import CONTAINERS, NodeKind, RelationType
from taskmanager.core.models import Node, NodeRelation
from taskmanager.core.status import Merge, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs
from taskmanager.web.app import create_app


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(worktree: Path, path: str, content: str | None, message: str) -> str:
    """Writes `content` to `path` (None deletes it) and commits everything in the worktree."""
    target = worktree / path
    if content is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    git(worktree, "add", "-A")
    git(worktree, "commit", "-q", "-m", message)
    return git(worktree, "rev-parse", "HEAD")


def make_repo(root: Path, name: str) -> Path:
    return copy_repo(root.parent / "origins" / f"{name}.git", root / name)


def _scratch(repo: Path, label: str) -> Path:
    return repo.parent.parent / "scratch" / f"{repo.name}-{label.replace('/', '-')}"


def on_branch(
    repo: Path, branch: str, path: str, content: str | None, base: str = "origin/main"
) -> str:
    """Commits to `branch`, cutting it from `base` when it does not exist yet, without checking
    it out in the clone."""
    scratch = _scratch(repo, branch)
    exists = (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    if exists:
        git(repo, "worktree", "add", "-q", str(scratch), branch)
    else:
        git(repo, "worktree", "add", "-q", "--no-track", "-b", branch, str(scratch), base)
    sha = commit(scratch, path, content, f"{branch}: {path}")
    git(repo, "worktree", "remove", "--force", str(scratch))
    return sha


def push_main(repo: Path, path: str, content: str | None) -> str:
    """Moves `origin/main` by one commit, as another agent's landing would."""
    git(repo, "fetch", "-q", "origin")
    scratch = _scratch(repo, "main")
    git(repo, "worktree", "add", "-q", "--detach", str(scratch), "origin/main")
    sha = commit(scratch, path, content, f"main: {path}")
    git(scratch, "push", "-q", "origin", "HEAD:main")
    git(repo, "worktree", "remove", "--force", str(scratch))
    git(repo, "fetch", "-q", "origin")
    return sha


def branch_at(repo: Path, branch: str, ref: str = "origin/main") -> None:
    git(repo, "branch", "-q", "--no-track", branch, ref)


@pytest.fixture
def unsynced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connections skip the fsync each commit waits on, which on a loaded disk is most of a
    test's wall clock; nothing here outlives its process."""
    opened = DatabaseManager._create_connection

    def create(self: DatabaseManager, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = opened(self, *args, **kwargs)
        conn.execute("PRAGMA synchronous = OFF")
        return conn

    monkeypatch.setattr(DatabaseManager, "_create_connection", create)


class Templates:
    """Estates a build made once, each copied per test at a path of its own: a landing or a
    reopen that every test of a file starts from costs a few hundred milliseconds."""

    def __init__(self, base: Path) -> None:
        self._base = base
        self._built: dict[object, tuple[Path, ProjectConfig]] = {}

    def copy(self, key: object, build: Callable[[Path], Claims], dest: Path) -> Claims:
        """The estate `build` made under `key`, moved to `dest` with every path in it
        rewritten, opened as claims."""
        if key not in self._built:
            root = self._base / f"template-{len(self._built)}"
            root.mkdir()
            claims = build(root)
            claims.nodes.db.close()
            checkpoint(root)
            # git's sample hooks are over a third of the files a copy moves, and none runs.
            for hooks in list(root.rglob("hooks")):
                if hooks.parent.name == ".git" or hooks.parent.name.endswith(".git"):
                    shutil.rmtree(hooks)
            self._built[key] = (root, claims.config)
        root, config = self._built[key]
        moved = relocate(root, dest, str(root))
        return closed_with_test(Claims.open(moved / "estate", config))


_TEMPLATE: dict[str, Path] = {}


def _databases(base: Path) -> Path:
    """`.taskmanager` with its schemas applied, built once per process under `base`, the run's
    base temp directory: a test writes into its estate, so it takes a copy and leaves the
    template untouched."""
    if "databases" not in _TEMPLATE:
        _TEMPLATE["databases"] = _build_databases(base / "databases-template")
    return _TEMPLATE["databases"]


def _build_databases(root: Path) -> Path:
    root.mkdir()
    tm_dir = root / ".taskmanager"
    tm_dir.mkdir()
    with DatabaseManager(tm_dir) as manager:
        manager.init_all()
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return tm_dir


def make_estate(
    tmp_path: Path, repos: tuple[str, ...] = ("api",), config: ProjectConfig | None = None
) -> Claims:
    root = tmp_path / "estate"
    root.mkdir()
    for name in repos:
        make_repo(root, name)
    cfg = config or gated(*repos)
    tm_dir = root / ".taskmanager"
    shutil.copytree(_databases(tmp_path.parent), tm_dir)
    (tm_dir / "config.yaml").write_text(
        yaml.safe_dump(cfg.model_dump(mode="json", exclude_defaults=True))
    )
    return closed_with_test(Claims.open(root, cfg))


def gated(*repos: str) -> ProjectConfig:
    """A config giving each repository a main gate, so discovery offers the nodes in it."""
    return ProjectConfig(
        repos={
            r: RepoConfig(
                push=True, gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")}
            )
            for r in repos
        }
    )


def add(
    claims: Claims,
    node_id: str,
    kind: NodeKind = NodeKind.TASK,
    *,
    parent: str | None = None,
    repo: str | None = "api",
    merge: Merge = Merge.SPEC,
    review: bool | None = None,
    fix: bool | None = None,
    status: Status = Status.READY,
    models: list[str] | None = None,
    files: list[str] | None = None,
    depends: tuple[str, ...] = (),
    checks: bool = True,
    **columns: object,
) -> None:
    """Saves a node straight through the repository: these tests exercise the claims engine,
    not the write-time validation in front of it. A task gets a proved check unless `checks` is
    off, so the hold on unproved work holds only a test's own."""
    container = kind in CONTAINERS
    reviewed = (not container) if review is None else review
    claims.nodes.save_node(
        Node(
            id=node_id,
            kind=kind,
            title=node_id,
            status=status,
            target_repo=None if container else repo,
            review=reviewed,
            fix=reviewed if fix is None else fix,
            merge=merge,
            acceptable_models=models or [],
            frontmatter={"declared_files": files} if files else {},
            **columns,
        )
    )
    if parent is not None:
        claims.nodes.add_relation(
            NodeRelation(source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS)
        )
    for dep in depends:
        claims.nodes.add_relation(
            NodeRelation(source_id=node_id, target_id=dep, relation_type=RelationType.DEPENDS_ON)
        )
    if kind == NodeKind.TASK and checks:
        checked(claims.nodes, node_id)


def declare(claims: Claims, node_id: str, *paths: str) -> None:
    """Adds `paths` to the files `node_id` declares, as `tm task update --set declared_files` does."""
    node = stored(claims, node_id)
    declared = node.frontmatter.get("declared_files") or []
    claims.nodes.save_node(
        node.model_copy(
            update={"frontmatter": {**node.frontmatter, "declared_files": [*declared, *paths]}}
        )
    )


def stored(claims: Claims, node_id: str) -> Node:
    found = claims.nodes.get_node(node_id)
    assert found is not None
    return found


def section(claims: Claims, node_id: str, key: str) -> str:
    found = claims.nodes.get_section(node_id, key)
    return found.content if found else ""


GATE_SCRIPT = """
import pathlib, sys
worktree, log = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
listed = worktree / "failing.txt"
names = listed.read_text().split() if listed.exists() else []
cases = "".join(f'<testcase classname="suite" name="{n}"><failure/></testcase>' for n in names)
(worktree / "report.xml").write_text(
    f'<testsuite><testcase classname="suite" name="ok"/>{cases}</testsuite>'
)
with log.open("a") as out:
    out.write(worktree.name + "\\n")
sys.exit(1 if names else 0)
"""


def junit_gate(tmp_path: Path) -> Gate:
    """A gate that fails the tests named in the worktree's failing.txt, reports them as JUnit
    and logs the worktree it ran in (a baseline's is named `<job>-base`)."""
    script = tmp_path / "gate.py"
    script.write_text(GATE_SCRIPT)
    log = tmp_path / "gate.log"
    return Gate(
        command=f"{sys.executable} {script} {{worktree}} {log}", junit="report.xml", timeout=60
    )


def gate_runs(tmp_path: Path) -> list[str]:
    log = tmp_path / "gate.log"
    return log.read_text().split() if log.exists() else []


def attach_landing(claims: Claims, detach: bool = False) -> MergeJobs:
    """detach=False records jobs without spawning, so a test runs each one in-process."""
    return MergeJobs(
        claims.root, claims.config, claims, CacheRepository(claims.nodes.db), claims.jobs, detach
    )


def planned_now(root: Path) -> list[tuple[str, str]]:
    """The (node, step) pairs the estate document plans in its current wave, sorted."""
    with TestClient(create_app(root)) as client:
        doc = client.get("/api/estate").json()
    wave = doc["meta"]["wave"]
    return sorted(
        (node_id, step)
        for node_id, node in doc["nodes"].items()
        for at, step, state in node["sched"]
        if state == "planned" and at == wave
    )
