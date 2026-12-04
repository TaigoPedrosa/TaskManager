import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from typer.testing import CliRunner

from integration.flow_estate import initialised, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.lifecycle import claim, next_action
from taskmanager.core.models import Check, Finding, Lease, Note
from taskmanager.core.status import CheckResult, FindingState, Outcome, Severity, Status
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations import Operations
from taskmanager.engine.snapshot import apply_cycle, cycle_of

runner = CliRunner()


def tm(*args: str) -> None:
    res = runner.invoke(app, list(args))
    assert res.exit_code == 0, res.output


def repo(root: Path) -> NodeRepository:
    return create_container(root).get(NodeRepository)


def in_step(root: Path, node_id: str, claimed_from: Status) -> None:
    node_repo = repo(root)
    node = node_repo.get_node(node_id)
    assert node is not None
    node = node.model_copy(update={"status": claimed_from})
    node_repo.save_node(node)
    cycle = cycle_of(node, sensitive=False, findings=[])
    lease = Lease(
        task_id=node_id,
        agent_id="a",
        session_id="s",
        branch_name=f"tm/{node_id}",
        action=next_action(cycle),
        ttl_seconds=3600,
    )
    assert RuntimeRepository(node_repo.db).claim(lease, [], apply_cycle(node, claim(cycle)))


def seeded(root: Path) -> None:
    initialised(root)
    ops = create_container(root).get(Operations)
    spec = ops.add_spec("S", slug="S", order=3)
    first = ops.add_plan("first", spec, slug="P1", order=2)
    second = ops.add_plan("second", spec, slug="P2", order=5)
    ops.add_task("building", first, slug="build")
    ops.add_task("reviewing", first, slug="review")
    # The replacement's document restores before the one holding what it supersedes.
    ops.add_task("new", first, slug="new")
    ops.add_task("old", second, slug="old")
    ops.supersede("S-P2-old", "S-P1-new")
    node_repo = repo(root)
    for severity, breaks in (
        (Severity.BLOCKING, "a null id reads every tenant"),
        (Severity.MINOR, "y"),
    ):
        node_repo.add_finding(
            Finding(node_id="S-P1-review", severity=severity, at="a.py:1", breaks=breaks)
        )
    node_repo.answer_finding("S-P1-review", 1, FindingState.DISPUTED, "the id is never null")
    node_repo.add_check(
        Check(node_id="S-P1-review", deleted="a.py:guard", result=CheckResult.GREEN)
    )
    node_repo.add_check(
        Check(node_id="S-P1-review", deleted="a.py:guard", result=CheckResult.RED, test="test_g")
    )
    node_repo.add_note(Note(node_id="S-P1-review", text="verify row 1 red"))
    in_step(root, "S-P1-build", Status.READY)
    in_step(root, "S-P1-review", Status.IMPLEMENTED)
    tm("config", "set", "worktree_dir", str(root / "worktrees"), "-C", str(root))
    tm("config", "set", "max_merge_attempts", "5", "-C", str(root))


def test_export_restore_export_round_trips_steps_supersedes_ordinals_and_config(
    tmp_path: Path,
) -> None:
    source, fresh = tmp_path / "source", tmp_path / "fresh"
    source.mkdir()
    fresh.mkdir()
    seeded(source)
    building = repo(source).get_node("S-P1-build")
    assert building is not None and building.status == Status.IMPLEMENTING

    e1, e2 = tmp_path / "e1", tmp_path / "e2"
    tm("export", str(e1), "-C", str(source))
    tm("restore", str(e1), "-C", str(fresh))
    tm("export", str(e2), "-C", str(fresh))

    assert sorted(f.name for f in e1.iterdir()) == sorted(f.name for f in e2.iterdir())
    for f in sorted(e1.glob("*.json")):
        assert f.read_bytes() == (e2 / f.name).read_bytes(), f.name

    restored = repo(fresh)
    build, review = restored.get_node("S-P1-build"), restored.get_node("S-P1-review")
    assert build is not None and review is not None
    assert (build.status, build.claimed_from) == (Status.READY, None)
    assert (review.status, review.claimed_from, review.review_cycles) == (
        Status.IMPLEMENTED,
        None,
        0,
    )
    assert restored.get_findings("S-P1-review") == repo(source).get_findings("S-P1-review")
    assert len(restored.get_checks("S-P1-review")) == 2
    assert restored.get_checks("S-P1-review") == repo(source).get_checks("S-P1-review")
    assert [n.text for n in restored.get_notes("S-P1-review")] == ["verify row 1 red"]
    assert [f.state for f in restored.get_findings("S-P1-review")] == [
        FindingState.DISPUTED,
        FindingState.OPEN,
    ]
    assert restored.relations(RelationType.SUPERSEDES) == [("S-P1-new", "S-P2-old")]
    ordinals = {
        n.id: n.ordinal for k in (NodeKind.SPEC, NodeKind.PLAN) for n in restored.list_nodes(kind=k)
    }
    assert ordinals == {"S": 3, "S-P1": 2, "S-P2": 5}

    config_text = (e1 / "_config.json").read_text(encoding="utf-8")
    assert json.loads(config_text) == {"max_merge_attempts": 5}
    assert str(tmp_path) not in config_text
    assert ConfigStore(fresh).document() == {"max_merge_attempts": 5}


def test_restore_keeps_the_restoring_roots_worktree_dir_over_a_version_1_exports(
    tmp_path: Path,
) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    initialised(source)
    create_container(source).get(Operations).add_spec("S", slug="S")
    export = tmp_path / "e"
    tm("export", str(export), "-C", str(source))
    (export / "_format.json").write_text(
        json.dumps({"format": "tm-lifecycle", "version": 1}), encoding="utf-8"
    )
    (export / "_config.json").write_text(
        json.dumps({"worktree_dir": "/elsewhere/worktrees", "max_merge_attempts": 5}),
        encoding="utf-8",
    )
    initialised(target)
    tm("config", "set", "worktree_dir", str(target / "worktrees"), "-C", str(target))

    tm("restore", str(export), "-C", str(target))

    assert ConfigStore(target).document() == {
        "max_merge_attempts": 5,
        "worktree_dir": str(target / "worktrees"),
    }
    assert repo(target).get_node("S") is not None


def test_restore_of_an_export_holding_only_machine_local_config_clears_the_targets_shared_keys(
    tmp_path: Path,
) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    initialised(source)
    create_container(source).get(Operations).add_spec("S", slug="S")
    tm("config", "set", "worktree_dir", str(source / "worktrees"), "-C", str(source))
    export = tmp_path / "e"
    tm("export", str(export), "-C", str(source))
    initialised(target)
    tm("config", "set", "worktree_dir", str(target / "worktrees"), "-C", str(target))
    tm("config", "set", "max_merge_attempts", "9", "-C", str(target))

    tm("restore", str(export), "-C", str(target))

    assert ConfigStore(target).document() == {"worktree_dir": str(target / "worktrees")}
    assert json.loads((export / "_config.json").read_text(encoding="utf-8")) == {}


def landed_and_rejected(root: Path) -> None:
    """Plan P landed on its target and its review rejected it: on its target at REVIEWED, which
    its status alone cannot tell."""
    initialised(root)
    ops = create_container(root).get(Operations)
    plan = ops.add_plan("P", ops.add_spec("S", slug="S"), slug="P", review=True, fix=True)
    child = ops.add_task("C", plan, slug="C", merge="parent")
    node_repo = repo(root)
    for node_id, update in (
        (child, {"status": Status.COMPLETED}),
        (plan, {"status": Status.REVIEWED, "outcome": Outcome.REJECT, "on_target": True}),
    ):
        node = node_repo.get_node(node_id)
        assert node is not None
        node_repo.save_node(node.model_copy(update=update))


def on_target(root: Path) -> dict[str, bool]:
    return {n.id: n.on_target for n in repo(root).list_nodes()}


def test_export_restore_export_round_trips_a_rejected_plan_on_its_target(tmp_path: Path) -> None:
    source, fresh = tmp_path / "source", tmp_path / "fresh"
    source.mkdir()
    fresh.mkdir()
    landed_and_rejected(source)

    e1, e2 = tmp_path / "e1", tmp_path / "e2"
    tm("export", str(e1), "-C", str(source))
    tm("restore", str(e1), "-C", str(fresh))
    tm("export", str(e2), "-C", str(fresh))

    assert on_target(fresh) == on_target(source) == {"S": False, "S-P": True, "S-P-C": True}
    for f in sorted(e1.glob("*.json")):
        assert f.read_bytes() == (e2 / f.name).read_bytes(), f.name


def test_restore_of_a_version_3_export_puts_on_target_only_what_it_states_landed_or_completed(
    tmp_path: Path,
) -> None:
    source, fresh = tmp_path / "source", tmp_path / "fresh"
    source.mkdir()
    fresh.mkdir()
    landed_and_rejected(source)
    export = tmp_path / "e"
    tm("export", str(export), "-C", str(source))
    (export / "_format.json").write_text(
        json.dumps({"format": "tm-lifecycle", "version": 3}), encoding="utf-8"
    )
    for f in export.glob("*.json"):
        f.write_text(re.sub(r'\n *"on_target": (true|false),', "", f.read_text(encoding="utf-8")))
    assert '"on_target"' not in "".join(f.read_text() for f in export.glob("*.json"))

    tm("restore", str(export), "-C", str(fresh))

    assert on_target(fresh) == {"S": False, "S-P": False, "S-P-C": True}


def archived_events(root: Path) -> int:
    with closing(sqlite3.connect(root / ".taskmanager" / "archive.db")) as conn:
        return conn.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0]


def test_export_and_restore_carry_the_archive(tmp_path: Path) -> None:
    source, fresh, out = tmp_path / "source", tmp_path / "fresh", tmp_path / "out"
    source.mkdir()
    fresh.mkdir()
    initialised(source)
    ops = create_container(source).get(Operations)
    spec = ops.add_spec("Finished", slug="DONE")
    plan = ops.add_plan("p", spec, slug="P", review=False, fix=False)
    task = ops.add_task("t", plan, slug="T")
    tm("task", "abandon", task, "--note", "dropped", "-C", str(source))
    tm("spec", "archive", spec, "-C", str(source))
    held = archived_events(source)
    assert held > 0

    tm("export", str(out), "-C", str(source))
    tm("restore", str(out), "-C", str(fresh))

    assert (out / "archive.db").is_file()
    listed = runner.invoke(app, ["spec", "list", "--archived", "--json", "-C", str(fresh)])
    assert [row["id"] for row in json.loads(listed.stdout)] == [spec]
    assert archived_events(fresh) == held
    assert not any(spec in f.name for f in out.glob("*.json"))
