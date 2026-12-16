import fcntl
import json
import os
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import yaml
from click.testing import Result
from lifecycle_estate import add, gated, make_repo, on_branch, push_main
from support.clock import FakeClock
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.commands.task_read import _lease_doc
from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Lease, NodeSection
from taskmanager.core.status import Action, Merge, Outcome, Status
from taskmanager.engine import verification as verification_module
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims import codegraph as codegraph_helpers
from taskmanager.engine.claims.codegraph import codegraph_lines
from taskmanager.engine.config import ProjectConfig
from taskmanager.engine.doctor import CODEGRAPH_INSTALL


class FakeCodegraph:
    """Answers each `codegraph` call in process from `answers`, and moves the clock for the time a
    call that never returns would have taken."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: list[str] = []
        self.answers: dict[str, Any] = {}

    def __call__(
        self, argv: list[str], timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        cmd, rest = argv[1], argv[2:]
        self.calls.append(" ".join(argv[1:]))
        answers = self.answers
        if answers.get("blocks") == cmd:
            self.clock.advance(timeout or 0)
            raise subprocess.TimeoutExpired(argv, timeout or 0)
        if answers.get("cannot_run") == cmd:
            raise FileNotFoundError(argv[0])
        if answers.get("fails") == cmd:
            return self._done(argv, 1, stderr=f"{cmd} broke")
        out = ""
        if cmd == "init":
            gate = answers.get("init_gate")
            if gate is not None:
                assert gate.wait(30), "init was never released"
            self.clock.advance(answers.get("init_seconds", 0))
            if not answers.get("init_leaves_no_index"):
                indexed(Path(rest[-1]), "init")
        elif cmd == "sync" and not (Path(rest[-1]) / ".codegraph" / "codegraph.db").is_file():
            return self._done(argv, 1, stderr="not initialized")
        elif cmd == "node":
            out = self._node(rest[rest.index("-f") + 1])
        elif cmd == "impact":
            out = self._impact(rest[0])
        elif cmd == "query":
            out = self.answers.get("query", "[]")
        return self._done(argv, 0, out)

    @staticmethod
    def _done(
        argv: list[str], code: int, stdout: str = "", stderr: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def _node(self, path: str) -> str:
        users = self.answers.get("users", {}).get(path)
        if users is None:
            users = "no other indexed file depends on it"
        elif isinstance(users, list):
            users = f"used by {len(users)} files: {', '.join(users)}"
        listing = [f"**{path}** — 1 symbol, {users}", "", "**Symbols**"]
        for name, kind in self.answers.get("symbols", {}).get(path, []):
            listing.append(f"- `{name}` ({kind}) () — :1")
        return "\n".join(listing)

    def _impact(self, name: str) -> str:
        found = self.answers.get("impact", {}).get(name)
        if found is None:
            return f'Symbol "{name}" not found'
        if isinstance(found, list):
            return json.dumps({"symbol": name, "affected": [{"filePath": f} for f in found]})
        return json.dumps(found)


def install_codegraph(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> FakeCodegraph:
    """Puts a `codegraph` on PATH for `shutil.which` to find, and answers every run of it with the
    returned fake; the real file is never executed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codegraph").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (bin_dir / "codegraph").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    fake = FakeCodegraph(clock)
    monkeypatch.setattr(codegraph_helpers, "run_in_group", fake)
    monkeypatch.setattr(verification_module, "run_in_group", fake)
    return fake


@pytest.fixture
def codegraph(clock: FakeClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeCodegraph:
    return install_codegraph(clock, monkeypatch, tmp_path)


def make_estate(
    estate: Path, repos: tuple[str, ...] = ("api",), config: ProjectConfig | None = None
) -> Claims:
    """Claims over the template estate, whose databases are already built, with a clone of a
    bare origin per repository."""
    for name in repos:
        make_repo(estate, name)
    cfg = config or gated(*repos)
    (estate / ".taskmanager" / "config.yaml").write_text(
        yaml.safe_dump(cfg.model_dump(mode="json", exclude_defaults=True))
    )
    return closed_with_test(Claims.open(estate, cfg))


def indexed(checkout: Path, source: str = "checkout") -> Path:
    """A codegraph index in `checkout`, holding a row only a copy of it carries."""
    (checkout / ".codegraph").mkdir(exist_ok=True)
    index = checkout / ".codegraph" / "codegraph.db"
    with closing(sqlite3.connect(index)) as db:
        db.execute("CREATE TABLE marker (source TEXT)")
        db.execute("INSERT INTO marker VALUES (?)", (source,))
        db.commit()
    return index


def marker(tree: Path) -> list[tuple[str]]:
    with closing(sqlite3.connect(tree / ".codegraph" / "codegraph.db")) as db:
        return db.execute("SELECT source FROM marker").fetchall()


class Tree(NamedTuple):
    checkout: Path
    worktree: Path
    lock: Path


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    checkout, worktree = tmp_path / "checkout", tmp_path / "worktree"
    checkout.mkdir()
    worktree.mkdir()
    return Tree(checkout, worktree, tmp_path / "lock")


def lines_of(
    tree: Tree, declared: tuple[str, ...] = (), held: dict[str, dict[str, str]] | None = None
) -> list[str]:
    return codegraph_lines(tree.checkout, tree.worktree, list(declared), held or {}, tree.lock)


def test_a_worktree_is_seeded_with_a_copy_of_the_checkouts_index_and_synced_without_an_init(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    indexed(tree.checkout)

    assert lines_of(tree) == [f"ready {tree.worktree}"]

    assert marker(tree.worktree) == [("checkout",)]
    assert codegraph.calls == [f"sync --quiet {tree.worktree}"]
    assert not tree.lock.exists()


def test_each_declared_symbol_whose_dependents_sit_in_a_held_file_names_that_file_and_its_holder(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    indexed(tree.checkout)
    codegraph.answers = {
        "symbols": {
            "src/a.py": [
                ["run", "method"],
                ["helper", "function"],
                ["Box", "class"],
                ["open", "method"],
                ["helper", "function"],
            ],
            "src/lone.py": [["alone", "function"]],
        },
        "users": {"src/a.py": ["src/b.py", "src/c.py"], "src/lone.py": ["src/c.py"]},
        "impact": {
            "run": ["src/b.py"],
            "helper": ["src/a.py", "src/b.py"],
            "Box": ["src/a.py"],
            "Box.open": ["src/a.py", "src/b.py", "src/c.py"],
            "alone": ["src/b.py"],
        },
    }

    lines = lines_of(
        tree, ("src/a.py", "src/lone.py", "src/new.py"), {"src/b.py": {"T2": "src/b.py"}}
    )

    assert lines == [
        f"ready {tree.worktree}",
        "run reaches src/b.py held by T2 (src/b.py)",
        "helper reaches src/b.py held by T2 (src/b.py)",
        "Box.open reaches src/b.py held by T2 (src/b.py)",
    ]
    assert not [c for c in codegraph.calls if c.startswith("impact alone")]


def test_a_declared_file_no_other_indexed_file_depends_on_is_never_asked_about(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    indexed(tree.checkout)
    codegraph.answers = {"symbols": {"src/a.py": [["run", "function"]]}}

    assert lines_of(tree, ("src/a.py",), {"src/b.py": {"T2": "src/b.py"}}) == [
        f"ready {tree.worktree}"
    ]
    assert not [c for c in codegraph.calls if c.startswith("impact")]


@pytest.mark.parametrize(
    "users",
    [
        f"used by 9 files: {', '.join(f'src/c{i}.py' for i in range(1, 9))}, +1 more",
        "imported by src/b.py",
    ],
)
def test_a_listing_naming_only_some_dependents_sends_each_symbol_to_impact(
    codegraph: FakeCodegraph, tree: Tree, users: str
) -> None:
    indexed(tree.checkout)
    codegraph.answers = {
        "symbols": {"src/a.py": [["run", "function"]]},
        "users": {"src/a.py": users},
        "impact": {"run": ["src/b.py"]},
    }

    lines = lines_of(tree, ("src/a.py",), {"src/b.py": {"T2": "src/b.py"}})

    assert lines == [f"ready {tree.worktree}", "run reaches src/b.py held by T2 (src/b.py)"]


def test_an_impact_answer_that_names_no_affected_files_adds_one_unavailable_line(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    indexed(tree.checkout)
    codegraph.answers = {
        "symbols": {"src/a.py": [["run", "function"]]},
        "users": {"src/a.py": ["src/b.py"]},
        "impact": {"run": {"symbol": "run"}},
    }

    lines = lines_of(tree, ("src/a.py",), {"src/b.py": {"T2": "src/b.py"}})

    assert lines == [
        f"ready {tree.worktree}",
        "unavailable (codegraph impact run printed no affected files)",
    ]


def test_a_codegraph_that_cannot_be_started_stands_with_one_line_naming_the_error(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    indexed(tree.checkout)
    codegraph.answers["cannot_run"] = "sync"

    assert lines_of(tree) == ["unavailable (sync could not run (FileNotFoundError))"]


def test_an_init_lock_another_process_holds_past_the_budget_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_BUDGET", 0)
    with tree.lock.open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)

        assert lines_of(tree) == ["unavailable (init lock wait timed out)"]

    assert codegraph.calls == []


def test_a_symbol_codegraph_has_not_indexed_reaches_no_file(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    indexed(tree.checkout)
    codegraph.answers = {
        "symbols": {"src/a.py": [["run", "function"]]},
        "users": {"src/a.py": ["src/b.py"]},
    }

    assert lines_of(tree, ("src/a.py",), {"src/b.py": {"T2": "src/b.py"}}) == [
        f"ready {tree.worktree}"
    ]
    assert "impact run --depth 1 --json -p " + str(tree.worktree) in codegraph.calls


def test_no_index_and_no_codegraph_cli_print_no_line_and_leave_the_worktree_bare(
    tree: Tree,
) -> None:
    assert lines_of(tree) == []
    assert not (tree.worktree / ".codegraph").exists()


def test_a_checkout_with_no_index_is_inited_once_then_seeds_the_worktree_under_a_lock(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    assert lines_of(tree) == [f"ready {tree.worktree}"]

    assert codegraph.calls == [f"init -y {tree.checkout}", f"sync --quiet {tree.worktree}"]
    assert marker(tree.checkout) == marker(tree.worktree) == [("init",)]
    assert tree.lock.is_file()


def test_a_codegraph_directory_holding_no_database_is_inited(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    (tree.checkout / ".codegraph").mkdir()
    (tree.checkout / ".codegraph" / ".gitignore").write_text("*\n!.gitignore\n", encoding="utf-8")

    assert lines_of(tree) == [f"ready {tree.worktree}"]
    assert codegraph.calls[0] == f"init -y {tree.checkout}"


def test_two_claims_racing_on_a_checkout_with_no_index_run_init_once_and_both_seed(
    codegraph: FakeCodegraph, tree: Tree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, first_in_init, second_waiting = (threading.Event() for _ in range(3))
    codegraph.answers["init_gate"] = release
    real_call, real_sleep = codegraph_helpers._codegraph, time.sleep

    def call(*args: str, **kwargs: Any) -> str:
        if args[0] == "init":
            first_in_init.set()
        return real_call(*args, **kwargs)

    def sleep(seconds: float) -> None:
        if threading.current_thread().name == "second":
            second_waiting.set()
        real_sleep(seconds)

    monkeypatch.setattr(codegraph_helpers, "_codegraph", call)
    monkeypatch.setattr(codegraph_helpers.time, "sleep", sleep)
    worktrees = {name: tmp_path / name for name in ("first", "second")}
    seen: dict[str, list[str]] = {}

    def run(name: str) -> None:
        worktrees[name].mkdir()
        seen[name] = codegraph_lines(tree.checkout, worktrees[name], [], {}, tree.lock)

    threads = [threading.Thread(target=run, args=(n,), name=n) for n in worktrees]
    threads[0].start()
    assert first_in_init.wait(30), "the first claim never reached init"
    threads[1].start()
    assert second_waiting.wait(30), "the second claim never waited on the init lock"
    release.set()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive(), thread.name

    assert [c for c in codegraph.calls if c.startswith("init")] == [f"init -y {tree.checkout}"]
    assert seen == {name: [f"ready {path}"] for name, path in worktrees.items()}
    assert [marker(path) for path in worktrees.values()] == [[("init",)]] * 2


def test_an_init_that_fails_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    codegraph.answers["fails"] = "init"

    assert lines_of(tree) == ["unavailable (codegraph init failed with exit code 1: init broke)"]
    assert not (tree.worktree / ".codegraph").exists()


def test_an_init_past_its_timeout_stands_with_one_line_that_quotes_no_command(
    clock: FakeClock, codegraph: FakeCodegraph, tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.into(
        "taskmanager.engine.claims.core",
        "taskmanager.engine.claims.sweep",
        "taskmanager.engine.claims.codegraph",
    )
    codegraph.answers["blocks"] = "init"
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_INIT_TIMEOUT", 0.5)
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_TIMEOUT", 600)

    (line,) = lines_of(tree)

    assert line == "unavailable (init timed out after 0.5 s)"
    assert not {"'", '"', "[", "]", "`"} & set(line)
    assert "codegraph" not in line


def test_the_init_timeout_is_separate_from_and_longer_than_the_call_timeout() -> None:
    assert codegraph_helpers.CODEGRAPH_INIT_TIMEOUT > codegraph_helpers.CODEGRAPH_TIMEOUT


def test_an_init_that_leaves_no_index_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    codegraph.answers["init_leaves_no_index"] = True

    assert lines_of(tree) == [f"unavailable (codegraph init left no index in {tree.checkout})"]


def test_an_index_with_no_codegraph_cli_stands_with_one_line_naming_the_install(
    tree: Tree,
) -> None:
    indexed(tree.checkout)

    assert lines_of(tree) == [
        f"unavailable (codegraph is not on PATH; install it: `{CODEGRAPH_INSTALL}`)"
    ]


def test_a_sync_that_fails_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    indexed(tree.checkout)
    codegraph.answers["fails"] = "sync"

    assert lines_of(tree) == ["unavailable (codegraph sync failed with exit code 1: sync broke)"]


def test_a_sync_past_the_call_timeout_stands_with_one_unavailable_line(
    clock: FakeClock, codegraph: FakeCodegraph, tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.into(
        "taskmanager.engine.claims.core",
        "taskmanager.engine.claims.sweep",
        "taskmanager.engine.claims.codegraph",
    )
    indexed(tree.checkout)
    codegraph.answers["blocks"] = "sync"
    monkeypatch.setattr(codegraph_helpers, "CODEGRAPH_TIMEOUT", 0.5)

    assert lines_of(tree) == ["unavailable (sync timed out after 0.5 s)"]


def test_an_index_that_cannot_be_copied_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, tree: Tree
) -> None:
    index = indexed(tree.checkout)
    index.write_bytes(b"not a database, though long enough to be read as one" * 4)

    assert lines_of(tree) == [f"unavailable (copying {index}: file is not a database)"]
    assert codegraph.calls == []


def claim(claims: Claims, node_id: str) -> tuple[list[str], Path]:
    """Claims `node_id` with its worktree cut inside the checkout, where codegraph would
    otherwise answer from the checkout's index."""
    result = claims.start(node_id, "agent-1", "s1", worktree_dir=claims.root / "api" / ".wt")
    assert result.action == Action.IMPLEMENT
    assert result.worktree is not None
    assert claims.runtime.get_lease(node_id) is not None
    return result.codegraph, Path(result.worktree)


def test_a_claim_hands_the_lines_of_its_worktree_with_the_files_other_leases_hold(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    indexed(claims.root / "api")
    add(claims, "T2", files=["src/b.py"])
    add(claims, "T1", files=["src/a.py"])
    claim(claims, "T2")
    codegraph.answers = {
        "symbols": {"src/a.py": [["run", "function"]]},
        "users": {"src/a.py": ["src/b.py"]},
        "impact": {"run": ["src/b.py"]},
    }

    lines, worktree = claim(claims, "T1")

    assert lines == [f"ready {worktree}", "run reaches src/b.py held by T2 (src/b.py)"]
    assert f"node -f src/a.py --symbols-only -p {worktree}" in codegraph.calls


def test_a_claim_asks_codegraph_once_per_file_its_scoped_keys_name_and_reads_held_scopes_by_file(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    indexed(claims.root / "api")
    push_main(claims.root / "api", "src/b.py", "class Store:\n    pass\n")
    push_main(
        claims.root / "api", "src/a.py", "def run() -> None:\n    return None\n\n\nOther = 1\n"
    )
    add(claims, "T2", files=["src/b.py::Store"])
    add(claims, "T1", files=["src/a.py::run", "src/a.py::Other"])
    claim(claims, "T2")
    codegraph.answers = {
        "symbols": {"src/a.py": [["run", "function"]]},
        "users": {"src/a.py": ["src/b.py"]},
        "impact": {"run": ["src/b.py"]},
    }

    lines, worktree = claim(claims, "T1")

    assert lines == [f"ready {worktree}", "run reaches src/b.py held by T2 (src/b.py::Store)"]
    assert [c for c in codegraph.calls if c.startswith("node") and c.endswith(str(worktree))] == [
        f"node -f src/a.py --symbols-only -p {worktree}",
        f"node -f T1.absent --symbols-only -p {worktree}",
    ]


def test_a_container_claim_reads_each_repositorys_declared_files_in_that_repositorys_worktree(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, repos=("api", "web"), config=gated("api", "web"))
    for repo in ("api", "web"):
        indexed(claims.root / repo)
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review_cycles=1,
    )
    add(
        claims,
        "A",
        parent="P",
        repo="api",
        status=Status.DONE,
        files=["src/a.py"],
        checks=False,
    )
    add(
        claims,
        "W",
        parent="P",
        repo="web",
        status=Status.DONE,
        files=["src/w.py"],
        checks=False,
    )
    for repo in ("api", "web"):
        on_branch(claims.root / repo, "tm/P", f"{repo}.txt", f"{repo}\n")

    result = claims.start("P", "fixer", "s1")

    assert result.action == Action.FIX
    api, web = result.worktrees["api"], result.worktrees["web"]
    assert result.codegraph == [f"ready {api}", f"ready {web}"]
    assert [c for c in codegraph.calls if c.startswith("node")] == [
        f"node -f src/a.py --symbols-only -p {api}",
        f"node -f src/w.py --symbols-only -p {web}",
    ]


def start(claims: Claims, node_id: str, *flags: str) -> Result:
    res = CliRunner().invoke(
        cli_app,
        [
            "task", "start", node_id, "--agent", "agent-1", "--session", "s1",
            "--worktree-dir", str(claims.root / "api" / ".wt"), *flags,
            "-C", str(claims.root),
        ],
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    return res


def test_task_start_prints_the_codegraph_lines_in_its_yaml_document(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    indexed(claims.root / "api")
    add(claims, "T1", files=["src/a.py"])

    claimed = yaml.safe_load(start(claims, "T1").output)

    assert claimed["codegraph"] == [f"ready {claimed['worktree']}"]


def test_task_start_json_with_codegraph_lines_is_one_document_on_stdout(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    indexed(claims.root / "api")
    add(claims, "T1", files=["src/a.py"])

    res = start(claims, "T1", "--json")

    assert res.stderr == ""
    claimed = json.loads(res.output)
    assert claimed["codegraph"] == [f"ready {claimed['worktree']}"]


def test_task_start_with_no_index_and_no_codegraph_cli_prints_no_codegraph_key(
    estate: Path,
) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1", files=["src/a.py"])

    claimed = yaml.safe_load(start(claims, "T1").output)

    assert claimed["worktree"] is not None
    assert "codegraph" not in claimed


def review_claim(claims: Claims, node_id: str = "T1") -> tuple[list[str], str]:
    result = claims.start(node_id, "reviewer", "s1")
    assert result.action == Action.REVIEW
    assert result.branch is not None
    return result.codegraph, result.branch


def reviewable(claims: Claims) -> tuple[Path, str]:
    """T1 awaiting review, its branch holding a file the checkout's working tree lacks."""
    repo = claims.root / "api"
    add(claims, "T1", status=Status.IMPLEMENTED, review=True, files=["src/a.py"])
    sha = on_branch(repo, claims.branch_of("T1"), "src/a.py", "from the branch\n")
    return repo, sha


def cached(claims: Claims, sha: str) -> Path:
    return claims.root / ".taskmanager" / "cache" / "codegraph" / sha


def test_a_review_claim_prints_ready_for_an_index_of_the_commit_under_review_and_reuses_it(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    repo, sha = reviewable(claims)

    lines, _ = review_claim(claims)

    tree = cached(claims, sha)
    assert lines == [f"ready {tree}"]
    assert (tree / "src" / "a.py").read_text(encoding="utf-8") == "from the branch\n"
    assert not (repo / "src" / "a.py").exists()
    assert (tree / ".codegraph" / "codegraph.db").is_file()
    assert not (repo / ".codegraph").exists()
    claims.runtime.release_lease("T1")
    inits = [c for c in codegraph.calls if c.startswith("init")]

    again, _ = review_claim(claims)

    assert again == [f"ready {tree}"]
    assert [c for c in codegraph.calls if c.startswith("init")] == inits


def test_a_review_claim_without_the_codegraph_cli_prints_no_codegraph_line(
    estate: Path,
) -> None:
    claims = make_estate(estate, config=gated("api"))
    reviewable(claims)

    lines, _ = review_claim(claims)

    assert lines == []


def test_a_review_claim_whose_index_fails_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    reviewable(claims)
    codegraph.answers["fails"] = "init"

    lines, _ = review_claim(claims)

    assert len(lines) == 1
    assert lines[0].startswith("unavailable (`codegraph init` failed with exit code 1: init broke")


def test_a_review_claim_whose_branch_names_no_commit_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1", status=Status.IMPLEMENTED, review=True, files=["src/a.py"])

    lines, branch = review_claim(claims)

    assert lines == [f"unavailable ({branch} names no commit in api)"]
    assert codegraph.calls == []


def test_a_review_claim_whose_cache_cannot_be_written_stands_with_one_unavailable_line(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    reviewable(claims)
    (claims.root / ".taskmanager" / "cache").write_text("a file, not a directory", encoding="utf-8")

    lines, _ = review_claim(claims)

    assert len(lines) == 1
    assert lines[0].startswith("unavailable (")


def test_a_container_review_claim_prints_one_ready_line_per_repository(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, repos=("api", "web"), config=gated("api", "web"))
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S", review=True, status=Status.IMPLEMENTED)
    add(claims, "A", parent="P", repo="api", review=False, fix=False, status=Status.DONE)
    add(claims, "W", parent="P", repo="web", review=False, fix=False, status=Status.DONE)
    shas = [
        on_branch(claims.root / repo, "tm/P", f"{repo}.txt", f"{repo}\n") for repo in ("api", "web")
    ]

    lines, _ = review_claim(claims, "P")

    assert shas[0] != shas[1]
    assert lines == [f"ready {cached(claims, sha)}" for sha in shas]


def lease_of(claims: Claims, node_id: str) -> dict[str, Any]:
    got = CliRunner().invoke(
        cli_app, ["task", "get", node_id, "--json", "--fields", "lease", "-C", str(claims.root)]
    )
    return json.loads(got.output)["lease"]


def test_a_container_reviews_lease_names_its_repositories_and_no_squash(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, repos=("api", "web"), config=gated("api", "web"))
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S", review=True, status=Status.IMPLEMENTED)
    add(claims, "A", parent="P", repo="api", review=False, fix=False, status=Status.DONE)
    add(claims, "W", parent="P", repo="web", review=False, fix=False, status=Status.DONE)
    claims.nodes.save_section(
        NodeSection(
            node_id="P",
            section_key="merge",
            ordinal=1,
            header="merge",
            content="squash: api aaaa111\nsquash: web bbbb222",
        )
    )

    started = claims.start("P", "reviewer", "s1")

    lease = lease_of(claims, "P")
    assert "squashes" not in lease
    assert lease["repos"] == started.repos == ["api", "web"]


def test_a_lease_names_the_agent_action_bases_remotes_and_worktrees_of_a_container_fix(
    estate: Path,
) -> None:
    claims = make_estate(estate, repos=("api", "web"), config=gated("api", "web"))
    add(claims, "S", NodeKind.SPEC)
    add(
        claims,
        "P",
        NodeKind.PLAN,
        parent="S",
        review=True,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review_cycles=1,
    )
    add(claims, "A", parent="P", repo="api", review=False, fix=False, status=Status.DONE)
    add(claims, "W", parent="P", repo="web", review=False, fix=False, status=Status.DONE)
    for repo in ("api", "web"):
        on_branch(claims.root / repo, "tm/P", f"{repo}.txt", f"{repo}\n")

    started = claims.start("P", "fixer", "s1", worktree_dir=claims.root / ".wt")

    lease = lease_of(claims, "P")
    assert started.action == Action.FIX
    assert (lease["agent_id"], lease["action"], lease["branch_name"]) == (
        "fixer",
        "fix",
        claims.branch_of("P"),
    )
    assert started.worktrees.keys() == {"api", "web"}
    assert lease["worktrees"] == started.worktrees
    assert lease["repos"] == started.repos
    assert lease["bases"] == {"api": "main", "web": "main"}
    assert lease["remotes"] == {"api": "origin", "web": "origin"}


def test_a_lease_lists_only_the_repositories_a_container_claim_cut(
    estate: Path,
) -> None:
    claims = make_estate(estate, repos=("api", "web"), config=gated("api", "web"))
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        status=Status.REVIEWED,
        outcome=Outcome.MERGE_FAILED,
        review_cycles=1,
    )
    add(claims, "A", parent="P", repo="api", review=False, fix=False, status=Status.DONE)
    add(claims, "W", parent="P", repo="web", review=False, fix=False, status=Status.DONE)
    on_branch(claims.root / "api", claims.branch_of("P"), "a.txt", "a\n")

    started = claims.start("P", "dev", "s1", worktree_dir=claims.root / ".wt")

    assert started.action == Action.FIX, started
    assert started.repos == ["api"]
    assert lease_of(claims, "P")["repos"] == ["api"]
    assert lease_of(claims, "P")["worktrees"] == started.worktrees


def test_a_lease_without_an_action_prints_as_the_bare_lease() -> None:
    lease = Lease(task_id="T-1", agent_id="a", session_id="s", branch_name="tm/T-1")
    doc = _lease_doc("T-1", lease, None)
    assert doc["branch_name"] == "tm/T-1"
    assert "repos" not in doc


def test_a_claim_names_no_holder_whose_edits_land_on_another_branch(
    codegraph: FakeCodegraph, estate: Path
) -> None:
    claims = make_estate(estate, config=gated("api"))
    indexed(claims.root / "api")
    add(claims, "P1", NodeKind.PLAN)
    add(claims, "P2", NodeKind.PLAN)
    add(claims, "T2", parent="P2", merge=Merge.PARENT, files=["src/b.py"])
    add(claims, "T1", parent="P1", merge=Merge.PARENT, files=["src/a.py"])
    claim(claims, "T2")
    codegraph.answers = {
        "symbols": {"src/a.py": [["run", "function"]]},
        "users": {"src/a.py": ["src/b.py"]},
        "impact": {"run": ["src/b.py"]},
    }

    lines, worktree = claim(claims, "T1")

    assert lines == [f"ready {worktree}"]
