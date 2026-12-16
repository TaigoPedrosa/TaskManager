"""A seeded estate for the web client's tests and design reviews.

    uv run python tests/web/seed_estate.py <empty|full|overflow|waitcycle|released> [--root DIR]

Everything is written through the real CLI; the only other writers are `Seed._write_declared`,
`Seed.prove` and `ConfigStore.set` (straight through the store, so the seeded history holds no
extra event), the landing jobs `Seed.settled` runs in this process, `archive_spec` and `lapse`; a
detached command's job is written with no runner launched, so it stays running. The estate
document, every event and every body print as the `STATIC_DATA` shape.

The estate is built on tmpfs: every tm write commits SQLite and git objects, which costs several
times more on a journaling disk.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import typer.main
import yaml
from click.testing import CliRunner, Result
from dishka import Container, make_container

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from support.owned import owned_args
from support.proofs import checked

from taskmanager.cli.main import app
from taskmanager.core.status import JobState
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.utils import to_db_timestamp
from taskmanager.di.container import TaskManagerProvider
from taskmanager.engine.archive import archive_spec
from taskmanager.engine.command import CommandJobs
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web.archived import Stores, archive_stores, bodies_with_archive, close_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.estate import build_estate
from taskmanager.web.events import Window, events_in

VARIANTS = ("empty", "full", "overflow", "waitcycle", "released")
# The implement lease the held run's backdated heartbeat outlives; long enough that the one
# still implementing outlasts any seed and read.
LEASE_SECONDS = 600


@contextmanager
def store(root: Path) -> Iterator[Container]:
    container = make_container(TaskManagerProvider(root))
    try:
        yield container
    finally:
        container.close()


runner = CliRunner()
# Typer's own runner rebuilds the click command tree on every `invoke`.
command = typer.main.get_command(app)


@contextmanager
def building() -> Iterator[None]:
    """What a build runs inside. A landing job runs in `Seed.settled`, in this process: a
    detached one is an interpreter importing taskmanager per landing, and the last one outlives
    the build. A detached command launches no runner either."""
    with (
        patch.object(MergeJobs, "_launch", lambda self, job: None),
        patch.object(CommandJobs, "_launch", lambda self, job, token: None),
    ):
        yield


class Seed:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.declared_before: dict[str, list[str] | None] = {}

    def tm(self, *args: str, code: int = 0) -> Result:
        res = runner.invoke(command, [*owned_args(self.root, args), "-C", str(self.root)])
        assert res.exit_code == code, f"tm {' '.join(args)}: {res.output} {res.exception!r}"
        return res

    def init(self) -> Result:
        """`tm init`, whose doctor probes `claude` and `codegraph`: the seed keeps nothing the
        probe prints, and a run of either costs a build seconds."""
        real = shutil.which

        def which(name: str, *args: Any, **kwargs: Any) -> str | None:
            if name in ("claude", "codegraph"):
                return None
            return real(name, *args, **kwargs)

        with patch.object(shutil, "which", which):
            return self.tm("init")

    def claim(self, node: str, agent: str = "agent") -> dict[str, Any]:
        res = self.tm("task", "start", node, "--agent", agent, "--session", "seed")
        step: dict[str, Any] = yaml.safe_load(res.stdout)
        return step

    def add(self, plan: str, slug: str, title: str, *extra: str, check: str = "") -> str:
        """The task, its check proved as a planner leaves it: `check` names the file its
        `file_exists` row reads, else it gets the suite's seeded row."""
        self.tm("task", "add", title, "--plan", plan, "--slug", slug, "--repo", "core", *extra)
        node = f"{plan}-{slug}"
        if check:
            self.tm("verify", "add", node, "--type", "file_exists", "--target", check)
        self.prove(node)
        return node

    def prove(self, node: str) -> None:
        """Records the red that proves each of `node`'s rows, straight through the store, so
        the seeded history holds no event for it."""
        with store(self.root) as container:
            checked(container.get(NodeRepository), node)

    def _write_declared(self, node: str, files: list[str] | None) -> list[str] | None:
        """Sets `node`'s declared files straight through the store, with no ledger event, so the
        seeded history is the one the CLI wrote; returns what it held."""
        with store(self.root) as container:
            return self._declare(container.get(NodeRepository), node, files)

    def _declare(
        self, nodes: NodeRepository, node: str, files: list[str] | None
    ) -> list[str] | None:
        stored = nodes.get_node(node)
        assert stored is not None
        before = stored.frontmatter.get("declared_files")
        frontmatter = {k: v for k, v in stored.frontmatter.items() if k != "declared_files"}
        if files is not None:
            frontmatter["declared_files"] = files
        nodes.save_node(stored.model_copy(update={"frontmatter": frontmatter}))
        return before

    def complete(self, node: str) -> None:
        """Closes the step, then puts back what `node` declared before `implement` listed its
        file: the seeded estate declares only what its own rows name."""
        self.tm("task", "complete", node)
        if node in self.declared_before:
            self._write_declared(node, self.declared_before.pop(node))

    def implement(
        self, node: str, agent: str = "agent", *, path: str = "", closes: int | None = None
    ) -> None:
        """Claims the step and commits a file on the node's branch, which a review's tree index
        and a landing both need; `closes` answers that finding with the commit. Two nodes given
        the same `path` conflict when the second lands."""
        worktree = Path(self.claim(node, agent)["worktree"])
        name = path or f"{node}-{agent}.txt"
        (worktree / name).write_text(f"{node} {agent}\n")
        git(worktree, "add", name)
        before = self._write_declared(node, None)
        self.declared_before.setdefault(node, before)
        self._write_declared(node, [*(before or []), name])
        git(worktree, "commit", "-q", "-m", node)
        if closes is not None:
            self.tm(
                "finding",
                "close",
                node,
                str(closes),
                "--commit",
                git(worktree, "rev-parse", "HEAD"),
            )

    def implemented(self, node: str, agent: str = "agent", *, path: str = "") -> None:
        self.implement(node, agent, path=path)
        self.complete(node)

    def rejected(self, node: str, breaks: str) -> None:
        self.claim(node, "reviewer")
        self.tm(
            "finding", "add", node, "--at", "src/report.py:build", "--breaks", breaks, "--blocking"
        )
        self.tm("task", "review", node, "--reject")

    def disputed(self, container: str, evidence: str) -> None:
        """Answers the container's finding by dispute, the one answer a fix does not merge unread:
        the container is reviewed again before it lands."""
        self.claim(container, "fixer")
        self.tm("finding", "dispute", container, "1", "--evidence", evidence)
        self.tm("task", "complete", container)

    def land(self, node: str) -> dict[str, Any]:
        merge = self.claim(node, "merger")
        assert merge["action"] == "merge", merge
        self.settled(merge["job"])
        return merge

    def archived(self, spec: str) -> None:
        """Moves `spec` to the archive now, with no clock; a move that fails stops the seed,
        since a spec left in the hot store reads as not archived. A running job refuses it: the
        archive moves the nodes a job still reads."""
        with (
            make_container(TaskManagerProvider(self.root)) as container,
            container.get(DatabaseManager).get_state_connection() as conn,
        ):
            running = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM jobs WHERE state = ?", (JobState.RUNNING.value,)
                )
            ]
        if running:
            raise RuntimeError(
                f"the seed could not archive {spec}: jobs still running: {', '.join(running)}"
            )
        try:
            archive_spec(self.root, spec)
        except Exception as exc:
            raise RuntimeError(f"the seed could not archive {spec}: {exc!r}") from exc

    def detached(self, node: str, *argv: str) -> str:
        """`argv` run under `node`'s step as `tm task heartbeat --detach` runs it; its job id.
        The claim's flags go before `--`: after it, they would be the command's."""
        with (
            store(self.root) as container,
            container.get(DatabaseManager).get_state_connection() as conn,
        ):
            agent, token = conn.execute(
                "SELECT agent_id, token FROM leases WHERE task_id = ?", (node,)
            ).fetchone()
        res = runner.invoke(
            command,
            ["task", "heartbeat", node, "--agent", agent, "--token", token, "--detach"]
            + ["-C", str(self.root), "--", *argv],
        )
        assert res.exit_code == 0, f"tm task heartbeat --detach: {res.output} {res.exception!r}"
        return res.stdout.strip()

    def settled(self, job: str) -> None:
        """Runs the landing `job` to the state it stops in."""
        landing = MergeJobs.open(self.root)
        try:
            landing.run(job)
        finally:
            landing.claims.close()
        with store(self.root) as container:
            found = container.get(JobRepository).get(job)
        assert found is not None and found.state != JobState.RUNNING, job


def git(cwd: Path, *args: str) -> str:
    run = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return run.stdout.strip()


def repository(root: Path) -> Path:
    """`core`, a clone of a bare origin, with a commit on `main`."""
    git(root, "init", "-q", "--bare", "-b", "main", str(root / "core.git"))
    git(root, "clone", "-q", str(root / "core.git"), str(root / "core"))
    core = root / "core"
    git(core, "commit", "-q", "--allow-empty", "-m", "init")
    git(core, "push", "-q", "origin", "HEAD:main")
    git(core, "fetch", "-q", "origin")
    return core


def base(s: Seed, *, review: bool = True) -> Path:
    core = repository(s.root)
    s.init()
    s.tm("config", "set", "repos.core.gates.main.command", "true")
    # Straight through the store, so the seeded history holds no extra event: the gate only
    # names its failures, and codegraph is a call each claim would otherwise wait on.
    store = ConfigStore(s.root)
    store.set("repos.core.gates.main.failing_pattern", r"^(FAIL \S+)$")
    store.set("repos.core.codegraph", "false")
    s.tm("config", "set", "worktree_dir", str(s.root / "worktrees"))
    flags = ("--review", "--fix") if review else ("--no-review", "--no-fix")
    s.tm("spec", "add", "Seeded estate", "--slug", "S1", *flags)
    s.tm("plan", "add", "Reports", "--spec", "S1", "--slug", "P1")
    s.tm("gate", "run", "core", "--spec", "S1")
    return core


def full(s: Seed) -> None:
    base(s)
    plan = "S1-P1"
    s.tm("config", "set", "archive.automatically_after_hours", "1")

    held = s.add(plan, "held", "Held by a lapsed lease")
    landed = s.add(plan, "landed", "Landed report totals", "--review", "--fix")
    implementing = s.add(plan, "implementing", "Implementing now")
    reviewing = s.add(plan, "reviewing", "Reviewing on the strong tier", "--review", "--fix")
    s.tm("task", "update", reviewing, "--set", 'review_models=["strong"]')
    fixing = s.add(plan, "fixing", "Fixing an open finding", "--review", "--fix")
    merging = s.add(plan, "merging", "Merging", "--review", "--fix")
    failing = s.add(plan, "failing", "Failing its step")
    owed = s.add(plan, "owed", "Owing an investigation")
    investigating = s.add(plan, "investigating", "Under investigation")
    queued = s.add(plan, "queued", "Queued for merge", "--no-review", "--no-fix")
    blocked = s.add(plan, "blocked", "Blocked by a task", "--depends-on", implementing)
    waiting = s.add(plan, "waiting", "Waiting on a decision")
    ready = s.add(plan, "ready", "Ready", "--depends-on", landed, check="shared.txt")
    overlap = s.add(plan, "overlap", "Shares a file with a started task")
    for node in (implementing, overlap):
        s.tm("task", "update", node, "--set", 'declared_files=["report.py"]')
    s.tm("plan", "add", "Follow-up", "--spec", "S1", "--slug", "P2")
    s.tm("task", "depends", "S1-P2", "--add", implementing)
    s.add("S1-P2", "inherited", "Inherits a plan's edge")

    s.tm(
        "task",
        "condition",
        "add",
        blocked,
        "--needs",
        "the release freeze lifts",
        "--command",
        "false",
    )
    figures = s.root / "figures.txt"
    figures.write_text("totals by source\n")
    s.tm("attach", ready, str(figures), "--caption", "Figures")

    # The run a lapsed lease leaves held; `seed` backdates its heartbeat.
    s.claim(held, "agent-held")
    s.claim(implementing, "agent-i")

    s.implemented(merging, "agent-m")
    s.claim(merging, "reviewer")
    s.tm("task", "review", merging, "--approve", "--clean")

    s.implement(landed, "agent-a", path="shared.txt")
    s.tm("note", "add", landed, "Totals sum the rows the sources report.")
    s.complete(landed)
    s.rejected(landed, "The total drops the sources whose date did not change.")
    s.implement(landed, "agent-b", path="shared.txt", closes=1)
    s.complete(landed)
    s.land(landed)
    # A gate that fails on the merge and on the target alike parks the job with no failing test.
    gate = ConfigStore(s.root)
    gate.set("repos.core.gates.parent.command", "exit 1")
    gate.set("repos.core.gates.parent.failing_pattern", r"^(FAIL \S+)$")
    s.land(merging)
    gate.unset("repos.core.gates.parent")

    s.implemented(reviewing)
    s.claim(reviewing, "reviewer")

    s.implemented(fixing)
    s.rejected(fixing, "The report omits the sources whose date did not change.")
    s.claim(fixing, "agent-f")

    for _ in range(3):
        s.claim(failing, "agent-x")
        s.tm("task", "release", failing)
    # The investigation its failure owes is spent, so the owner's decision follows.
    s.claim(failing, "agent-y")
    s.tm("task", "release", failing)
    for node in (owed, investigating):
        for _ in range(3):
            s.claim(node, "agent-x")
            s.tm("task", "release", node)
    s.claim(investigating, "agent-y")
    s.implemented(queued)

    s.tm(
        "decision",
        "add",
        "Which sources does the report keep?",
        "--slug",
        "keep",
        "--option",
        "all|All|Every source",
        "--option",
        "changed|Changed|Only changed sources",
        "--recommend",
        "changed",
        "--blocks",
        waiting,
    )
    s.tm(
        "decision",
        "add",
        "Which date does the report show?",
        "--slug",
        "date",
        "--option",
        "start|Start|The first day",
        "--option",
        "end|End|The last day",
    )
    s.tm(
        "decision",
        "answer",
        "decision-date",
        "--option",
        "end",
        "--rationale",
        "Readers look for the close.",
    )
    s.tm("decision", "add", "Should totals round?", "--slug", "round")
    s.tm("decision", "withdraw", "decision-round", "--reason", "Settled by the data format.")

    s.tm("spec", "add", "Old spec", "--slug", "OLD", "--no-review", "--no-fix")
    s.tm("plan", "add", "Old plan", "--spec", "OLD", "--slug", "P")
    s.add("OLD-P", "t", "Old task", "--no-review", "--no-fix")
    s.claim("OLD-P-t", "agent-old")
    s.tm("task", "release", "OLD-P-t")
    s.tm("task", "abandon", "OLD-P-t", "--note", "Replaced by the seeded estate.")
    # Before any landing job that runs on after its claim: a second writer on the estate makes
    # the move fail with a locked database.
    s.archived("OLD")

    s.tm("spec", "add", "Finished spec", "--slug", "FIN", "--no-review", "--no-fix")
    s.tm("plan", "add", "Finished plan", "--spec", "FIN", "--slug", "P", "--no-review", "--no-fix")
    merged = s.add("FIN-P", "t", "Merged", "--no-review", "--no-fix")
    deferred = s.add("FIN-P", "d", "Set aside", "--no-review", "--no-fix")
    superseded = s.add("FIN-P", "s", "Replaced", "--no-review", "--no-fix")
    s.tm("task", "defer", deferred, "--note", "Until the report has readers.")
    s.tm("task", "supersede", superseded, merged)
    s.implemented(merged)
    s.land(merged)
    s.land("FIN-P")
    s.land("FIN")

    s.tm("verify", "run", ready, "--ref", f"tm/{landed}")
    containers(s)


def containers(s: Seed) -> None:
    """A spec under its own review before its merge, and a plan whose landing job is still
    running."""
    s.tm("spec", "add", "Reviewed spec", "--slug", "S2", "--review", "--fix")
    s.tm("plan", "add", "Reviewed plan", "--spec", "S2", "--slug", "P", "--no-review", "--no-fix")
    task = s.add("S2-P", "t", "Lands with its spec", "--no-review", "--no-fix")
    s.implemented(task)
    s.land(task)
    s.land("S2-P")

    s.tm("plan", "add", "Reviewed twice", "--spec", "S2", "--slug", "Q", "--review", "--fix")
    task = s.add("S2-Q", "t", "Lands with its plan", "--no-review", "--no-fix")
    s.implemented(task)
    s.land(task)
    s.rejected("S2-Q", "the plan leaves the totals unchecked")
    s.disputed("S2-Q", "the totals are checked by the plan's own task")
    s.claim("S2-Q", "reviewer")
    s.tm("task", "review", "S2-Q", "--approve", "--clean")
    s.land("S2-Q")
    s.claim("S2", "reviewer")

    s.tm("plan", "add", "Landing", "--spec", "S1", "--slug", "P3", "--no-review", "--no-fix")
    task = s.add(
        "S1-P3", "t", "Lands with its plan", "--no-review", "--no-fix", "--merge", "parent"
    )
    s.implemented(task)
    s.land(task)
    # The landing job waits on a gate that never opens, so the plan is still landing when the
    # document is built.
    s.tm("config", "set", "repos.core.gates.parent.command", "sleep 300")
    ConfigStore(s.root).set("repos.core.gates.parent.failing_pattern", r"^(FAIL \S+)$")
    s.claim("S1-P3", "merger")


def empty(s: Seed) -> None:
    s.init()


def overflow(s: Seed) -> None:
    base(s)
    plan = "S1-P1"
    long = "-".join(["a-very-long-task-identifier"] * 4)
    dependencies = [s.add(plan, f"dep-{i:02d}", f"Dependency {i:02d}") for i in range(15)]
    s.add(plan, "many", "Depends on fifteen tasks", "--depends-on", ",".join(dependencies))
    s.add(plan, long, " ".join(["A title long enough to wrap across several lines"] * 4))
    for i in range(40):
        s.add(plan, f"ready-{i:02d}", f"Ready task {i:02d}")
    context = "\n\n".join(f"Paragraph {i}: " + "context " * 40 for i in range(8))
    assert len(context) > 2000
    s.tm(
        "decision",
        "add",
        "A decision with a long context",
        "--slug",
        "long",
        "--context",
        context,
        "--option",
        "a|A|First",
        "--option",
        "b|B|Second",
    )


def waitcycle(s: Seed) -> None:
    """Plan A-P holds one file in two tasks, A1 started, so A2 waits on it as an `overlap`
    blocker; plan B-P declares the same file and holds nothing, since its edits land on another
    branch. Plan C-P holds a wait cycle: C1 is implemented and depends on C2, which declares the
    file C1 holds, and E1 depends on C2."""
    base(s)
    for spec in ("A", "B", "C"):
        s.tm("spec", "add", f"Spec {spec}", "--slug", spec, "--no-review", "--no-fix")
        s.tm(
            "plan", "add", f"Plan {spec}", "--spec", spec, "--slug", "P", "--no-review", "--no-fix"
        )
    for plan, slug, file in (
        ("A", "1", "f"),
        ("A", "2", "f"),
        ("B", "1", "f"),
        ("B", "2", "g"),
        ("C", "1", "p"),
        ("C", "2", "p"),
    ):
        s.add(
            f"{plan}-P",
            slug,
            f"{plan}{slug} edits {file}",
            "--no-review",
            "--no-fix",
            "--set",
            f'declared_files=["{file}"]',
        )
    s.claim("A-P-1")
    s.implemented("C-P-1")
    s.tm("task", "depends", "C-P-1", "--add", "C-P-2")
    s.tm("spec", "add", "Spec E", "--slug", "E", "--no-review", "--no-fix")
    s.tm("plan", "add", "Plan E", "--spec", "E", "--slug", "P", "--no-review", "--no-fix")
    s.add("E-P", "1", "E1 follows C2", "--no-review", "--no-fix", "--depends-on", "C-P-2")


def released(s: Seed) -> None:
    """Two tasks of one plan declare report.py. The first is implemented and rejected, and its fix
    is released blocked on the second, which the first's hold would keep waiting: discovery lets
    the second start past that hold."""
    base(s)
    plan = "S1-P1"
    first = s.add(plan, "first", "Edits the report", "--review", "--fix")
    second = s.add(plan, "second", "Also edits the report")
    for node in (first, second):
        s.tm("task", "update", node, "--set", 'declared_files=["report.py"]')
    s.implemented(first, path="report.py")
    s.tm("task", "update", first, "--set", 'declared_files=["report.py"]')
    s.rejected(first, "the totals are wrong")
    s.claim(first, "fixer")
    s.tm("task", "release", first, "--blocked", "--depends", second)


BUILDERS: dict[str, Callable[[Seed], None]] = {
    "empty": empty,
    "full": full,
    "overflow": overflow,
    "waitcycle": waitcycle,
    "released": released,
}


def seed(root: Path, variant: str) -> None:
    for key, value in {"NAME": "Seed", "EMAIL": "seed@example.com"}.items():
        os.environ.setdefault(f"GIT_AUTHOR_{key}", value)
        os.environ.setdefault(f"GIT_COMMITTER_{key}", value)
    s = Seed(root)
    with building():
        BUILDERS[variant](s)
        if variant == "full":
            s.tm("config", "set", "lease_ttl", str(LEASE_SECONDS))
            # Wide enough that the steps running here leave the ready ones a slot in the wave now.
            s.tm("config", "set", "dispatch.slots", "37")
            s.tm("task", "heartbeat", "S1-P1-implementing")
            s.detached("S1-P1-implementing", "uv", "run", "pytest", "-q", "tests/test_report.py")
            lapse(root, "S1-P1-held", 2 * LEASE_SECONDS)


def lapse(root: Path, node: str, seconds: int) -> None:
    """Backdate a lease's heartbeat, so its run reads held however fast the seed ran. The age
    stays under the lease row's own TTL, so no sweep deletes it."""
    beat = to_db_timestamp(datetime.now(tz=UTC) - timedelta(seconds=seconds))
    with store(root) as container:
        db = container.get(DatabaseManager)
        with db.get_state_connection() as conn:
            conn.execute("UPDATE leases SET last_heartbeat = ? WHERE task_id = ?", (beat, node))
            db.spec_commit(conn)


@contextmanager
def _releasing(released: bool) -> Iterator[None]:
    if released:
        yield
        return
    with patch("taskmanager.web.estate.released_waits", lambda _: {}):
        yield


def document(root: Path, *, released: bool = True) -> dict[str, Any]:
    """The estate, every event and the body of every node in both stores, as `STATIC_DATA`.
    With `released` false discovery lets go of no hold, so a wait cycle stays a knot: the CLI
    writes none a hold can not break, and the schedule of one reads stuck."""
    with store(root) as container, _releasing(released):
        nodes = container.get(NodeRepository)
        jobs = container.get(JobRepository)
        cache = container.get(CacheRepository)
        ttl = ConfigStore(root).project().condition_ttl
        assets = root / ".taskmanager" / "assets"
        view = DisplayView(container.get(SnapshotBuilder), cache, ttl)
        hot: Stores = (view, BodyRepos(nodes, jobs, cache, ttl, assets))
        cold = archive_stores(root, cache, ttl, assets)
        try:
            estate = build_estate(hot, cold, datetime.now(tz=UTC))
            ids = list(estate["nodes"])
            return {
                "estate": estate,
                "events": events_in(Window(), hot, cold),
                "bodies": bodies_with_archive(view, hot[1], ids, lambda: cold),
            }
        finally:
            close_stores(cold)


def scratch() -> Path:
    """A new directory on tmpfs when there is one, else under the temp directory, inside
    `$TM_SEED_SCRATCH` when it is set."""
    shm = Path(os.environ.get("TM_SEED_SCRATCH", "/dev/shm"))
    return Path(tempfile.mkdtemp(prefix="tm-seed-", dir=shm if os.access(shm, os.W_OK) else None))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=VARIANTS)
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    root = args.root or scratch()
    root.mkdir(parents=True, exist_ok=True)
    try:
        seed(root, args.variant)
        json.dump(document(root, released=args.variant != "waitcycle"), sys.stdout)
    finally:
        if args.root is None:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
