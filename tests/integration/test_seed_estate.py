import gc
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from support.closing import closed_with_test
from support.seeds import VARIANTS, variant_dir

from taskmanager.core.models import Job
from taskmanager.core.status import JobKind
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"
SEEDED = SCRIPT.with_name("seeded.mjs")


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_seed(seed_cache: Path, variant: str) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(
        (variant_dir(variant, seed_cache) / "seed.json").read_text()
    )
    return document


@pytest.fixture(scope="module")
def built(seed_cache: Path) -> Path:
    """Builds the variants side by side, so a cold cache costs the slowest one, not their sum."""
    env = {**os.environ, "TM_SEED_CACHE": str(seed_cache)}
    script = Path(__file__).parents[1] / "support" / "seeds.py"
    builds = [
        subprocess.Popen([sys.executable, str(script), variant], env=env, stdout=subprocess.DEVNULL)
        for variant in VARIANTS
    ]
    assert [b.wait() for b in builds] == [0] * len(VARIANTS)
    return seed_cache


@pytest.fixture(scope="module")
def full(built: Path) -> dict[str, Any]:
    return read_seed(built, "full")


@pytest.fixture(scope="module")
def overflow(built: Path) -> dict[str, Any]:
    return read_seed(built, "overflow")


def runs(doc: dict[str, Any], **match: Any) -> list[dict[str, Any]]:
    return [r for r in doc["estate"]["runs"] if all(r[k] == v for k, v in match.items())]


def test_the_empty_variant_holds_no_nodes(built: Path) -> None:
    doc = read_seed(built, "empty")

    assert set(doc) == {"estate", "events", "bodies"}
    assert doc["estate"]["nodes"] == {}
    assert doc["estate"]["decisions"] == []
    assert doc["bodies"] == {}


def test_the_full_variant_holds_one_run_of_each_outcome(full: dict[str, Any]) -> None:
    outcomes = {r["outcome"] for r in full["estate"]["runs"]}

    assert {"complete", "reject", "approve", "merged", "release", "held"} <= outcomes


def test_the_full_variant_holds_a_decision_in_each_state(full: dict[str, Any]) -> None:
    states = {d["state"] for d in full["estate"]["decisions"]}

    assert {"open", "answered", "withdrawn"} <= states


def test_the_full_variant_holds_the_records_a_node_can_carry(full: dict[str, Any]) -> None:
    nodes, bodies = full["estate"]["nodes"], full["bodies"]

    assert bodies["S1-P1-landed"]["findings"]
    assert bodies["S1-P1-landed"]["notes"]
    assert bodies["S1-P1-blocked"]["conditions"]
    assert bodies["S1-P1-ready"]["node"]["frontmatter"]["attachments"]
    assert bodies["S1-P1-ready"]["verifications"][0]["last"]["passed"] is True
    assert nodes["S1-P1-ready"]["verify_failing"] == 0
    assert nodes["OLD"]["status"] == "ABANDONED"
    assert runs(full, node="OLD-P-t")
    assert bodies["OLD"]["node"]["id"] == "OLD"


def test_the_full_variant_holds_a_finished_spec_with_a_merged_a_deferred_and_a_superseded_task(
    full: dict[str, Any],
) -> None:
    nodes = full["estate"]["nodes"]

    assert {n: nodes[n]["status"] for n in ("FIN", "FIN-P", "FIN-P-t")} == {
        "FIN": "DONE",
        "FIN-P": "DONE",
        "FIN-P-t": "DONE",
    }
    assert nodes["FIN-P-d"]["status"] == "DEFERRED"
    assert nodes["FIN-P-s"]["status"] == "SUPERSEDED"
    assert full["bodies"]["FIN-P-s"]["node"]["superseded_by"]["id"] == "FIN-P-t"
    assert all(nodes[n]["status"] == "ABANDONED" for n in ("OLD", "OLD-P", "OLD-P-t"))
    assert full["estate"]["meta"]["specs"] == ["S1", "S2", "OLD", "FIN"]


def test_the_full_seed_holds_a_plan_reviewed_twice_with_a_fix_between(
    full: dict[str, Any],
) -> None:
    held = [(r["step"], r["round"], r["outcome"]) for r in runs(full, node="S2-Q")]

    assert held == [
        ("review", 1, "reject"),
        ("fix", 1, "complete"),
        ("review", 2, "approve"),
        ("merge", 1, "merged"),
    ]
    assert [(step, state) for _, step, state in full["estate"]["nodes"]["S2-Q"]["sched"]] == [
        ("review", "done"),
        ("fix", "done"),
        ("review", "done"),
        ("merge", "done"),
    ]
    live = [r for r in runs(full, node="S2") if r["outcome"] == "running"]
    assert [r["step"] for r in live] == ["review"]


def test_the_full_variant_reads_every_event_from_one_unbounded_window(full: dict[str, Any]) -> None:
    events = full["events"]

    assert events["total"] == len(events["events"]) > 0


def test_the_full_variant_holds_a_node_in_every_state_the_prototype_demo_shows(
    full: dict[str, Any],
) -> None:
    estate = full["estate"]
    nodes = estate["nodes"]
    now = datetime.fromisoformat(estate["meta"]["now"])

    def open_run(node: str, step: str, **match: Any) -> bool:
        return any(r["end"] is None for r in runs(full, node=node, step=step, **match))

    def landed(node: str) -> bool:
        return nodes[node]["status"] == "DONE"

    def landed_within_a_day(node: str) -> bool:
        merges = runs(full, node=node, step="merge")
        return landed(node) and any(
            r["end"] and now - datetime.fromisoformat(r["end"]) < timedelta(hours=24)
            for r in merges
        )

    holds = {t for d in estate["decisions"] if d["state"] == "open" for t in d["holds"]}
    checks: dict[str, Callable[[str], bool]] = {
        "S1-P1-implementing": lambda n: open_run(n, "implement", outcome="running"),
        "S1-P1-reviewing": lambda n: open_run(n, "review", tier="strong"),
        "S1-P1-fixing": lambda n: open_run(n, "fix") and nodes[n]["findings_open"] >= 1,
        "S1-P1-merging": lambda n: open_run(n, "merge", outcome="running"),
        "S1-P1-held": lambda n: bool(runs(full, node=n, outcome="held")),
        "S1-P1-failing": lambda n: nodes[n]["status"] == "FAILED",
        "S1-P1-owed": lambda n: nodes[n]["status"] == "FAILED" and nodes[n]["resume_at"],
        "S1-P1-investigating": lambda n: open_run(n, "investigate"),
        "S1-P1-queued": lambda n: (
            nodes[n]["status"] == "IMPLEMENTED"
            and not any(r["end"] is None for r in runs(full, node=n))
            and ["merge", "planned"] in [s[1:] for s in nodes[n]["sched"]]
        ),
        "S1-P1-blocked": lambda n: (
            nodes[n]["status"] == "READY" and any(not landed(d) for d in nodes[n]["deps"])
        ),
        "S1-P1-waiting": lambda n: n in holds,
        "S1-P1-landed": landed_within_a_day,
        "S1-P1-ready": lambda n: (
            nodes[n]["status"] == "READY"
            and bool(nodes[n]["deps"])
            and all(landed(d) for d in nodes[n]["deps"])
        ),
    }

    assert [n for n, check in checks.items() if not check(n)] == []


def test_the_overflow_variant_holds_long_columns_long_dependencies_and_a_long_context(
    overflow: dict[str, Any],
) -> None:
    nodes = overflow["estate"]["nodes"]
    ready = [n for n in nodes.values() if n["kind"] == "task" and n["status"] == "READY"]

    assert len(ready) >= 40
    assert max(len(n["deps"]) for n in nodes.values()) >= 15
    assert max(len(d["context"]) for d in overflow["estate"]["decisions"]) > 2000


def test_the_overflow_variant_holds_no_run(overflow: dict[str, Any]) -> None:
    assert overflow["estate"]["runs"] == []


def test_a_root_keeps_the_estate_and_no_root_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(module.tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(module, "seed", lambda root, variant: (root / ".taskmanager").mkdir())
    monkeypatch.setattr(
        module, "document", lambda root, released=True: {"estate": {}, "events": {}, "bodies": {}}
    )
    kept = tmp_path / "kept"

    for args in (["--root", str(kept)], []):
        monkeypatch.setattr(sys, "argv", ["seed_estate.py", "empty", *args])
        module.main()
        assert set(json.loads(capsys.readouterr().out)) == {"estate", "events", "bodies"}

    assert (kept / ".taskmanager").is_dir()
    assert list(scratch.glob("tm-seed-*")) == []


def test_seeded_reads_the_variant_when_the_cache_path_is_relative(
    built: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = SEEDED.parents[2]
    monkeypatch.setenv("TM_SEED_CACHE", os.path.relpath(built, repo))
    seed_json = variant_dir("empty", built) / "seed.json"
    before = seed_json.stat().st_mtime_ns
    entries = sorted(built.rglob("*"))
    script = (
        f"import {{ seeded }} from {json.dumps(SEEDED.as_uri())};"
        "console.log(JSON.stringify(Object.keys(seeded('empty'))));"
    )
    out = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )

    assert json.loads(out.stdout) == ["estate", "events", "bodies"]
    assert seed_json.stat().st_mtime_ns == before
    assert sorted(built.rglob("*")) == entries


def test_every_seeded_node_reads_its_state_and_blockers_as_tm_task_get_prints_them(
    seeded_estate: Callable[[str], Path], full: dict[str, Any]
) -> None:
    root = seeded_estate("full")
    tm = load().Seed(root).tm
    # The lease the seed lets lapse must not move between the document and the CLI's reads.
    tm("config", "set", "lease_ttl", "3600")
    nodes = full["estate"]["nodes"]

    live = {i: n for i, n in nodes.items() if not i.startswith("OLD")}
    assert len(live) > 10
    for node_id, node in live.items():
        got = json.loads(tm("task", "get", node_id, "--json").stdout)
        assert (node["state"], [b for b, _ in node["blocked_by"]]) == (
            got["state"],
            got["blocked_by"],
        ), node_id
    assert nodes["S1-P2-inherited"]["blocked_by"] == [["S1-P1-implementing", "inherited"]]
    assert nodes["S1-P1-overlap"]["blocked_by"] == [["S1-P1-implementing", "overlap"]]


def test_a_seed_whose_archive_of_old_fails_stops_and_names_it(
    fresh_estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load()

    def locked(root: Path, spec: str) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(module, "archive_spec", locked)

    with pytest.raises(RuntimeError, match=r"archive OLD: .*database is locked"):
        module.Seed(fresh_estate).archived("OLD")

    gc.collect()


def test_the_seed_refuses_to_archive_while_a_job_runs(
    fresh_estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load()
    subprocess.run(["git", "init", "-q", str(fresh_estate)], check=True)
    seed = module.Seed(fresh_estate)
    seed.tm("spec", "add", "Old spec", "--slug", "OLD", "--no-review", "--no-fix")
    seed.tm("plan", "add", "Old plan", "--spec", "OLD", "--slug", "P")
    seed.tm(
        "task",
        "add",
        "Old task",
        "--plan",
        "OLD-P",
        "--slug",
        "t",
        "--repo",
        ".",
        "--no-review",
        "--no-fix",
    )
    archived: list[str] = []
    monkeypatch.setattr(module, "archive_spec", lambda root, spec: archived.append(spec))
    db = closed_with_test(DatabaseManager(fresh_estate / ".taskmanager"))
    job = JobRepository(db).create(
        Job(kind=JobKind.MERGE, node_id="OLD-P-t", repo="core", target="main")
    )

    with pytest.raises(RuntimeError, match=rf"archive OLD: .*{job.id}"):
        seed.archived("OLD")

    gc.collect()
    assert archived == []
