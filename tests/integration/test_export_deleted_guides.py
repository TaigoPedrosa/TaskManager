import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from integration.flow_estate import initialised, quick_tm  # noqa: F401
from taskmanager.cli.common import EXPORT_FORMAT
from taskmanager.cli.main import app
from taskmanager.engine import stores
from taskmanager.engine.stores import Store

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TM_SESSION", raising=False)


def run(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def tm(root: Path, *args: str) -> str:
    done = run(root, *args)
    assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    return done.stdout


def estate(root: Path) -> Path:
    return initialised(root)


def spec(root: Path, slug: str) -> None:
    tm(root, "spec", "add", f"Spec {slug}", "--slug", slug)
    tm(root, "plan", "add", "Plan", "--spec", slug, "--slug", "P")
    tm(root, "task", "add", "Task", "--plan", f"{slug}-P", "--slug", "T")


def abandon(root: Path, slug: str) -> None:
    tm(root, "task", "abandon", f"{slug}-P-T", "--note", "dropped")


def deleted(root: Path, slug: str) -> None:
    spec(root, slug)
    abandon(root, slug)
    tm(root, "spec", "delete", slug, "--why", "trash", "--by", "alice")


def guide(root: Path, role: str, text: str) -> None:
    source = root.parent / f"{role}.src"
    source.write_text(text, encoding="utf-8")
    tm(root, "guide", "add", role, "--file", str(source), "--why", "W", "--by", "me")


def guide_file(root: Path, role: str) -> Path:
    return root / ".taskmanager" / "guides" / f"{role}.md"


def table(root: Path, store: Store, query: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(stores.path(root, store))) as conn:
        return conn.execute(query).fetchall()


def guide_events(root: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(root / ".taskmanager" / "audit.db")) as conn:
        return conn.execute(
            "SELECT command, target_id, actor_id, payload_json FROM ledger_events "
            "WHERE command LIKE 'guide_%' ORDER BY id"
        ).fetchall()


def test_export_and_restore_round_trip_deleted_db_and_guide_files(tmp_path: Path) -> None:
    source = estate(tmp_path / "source")
    deleted(source, "S")
    guide(source, "implement", "Local rule.\n")
    guide(source, "fix", "Another.\n")
    out = tmp_path / "out"
    tm(source, "export", str(out))

    assert json.loads((out / "_format.json").read_text()) == EXPORT_FORMAT
    assert EXPORT_FORMAT["version"] == 10
    assert (out / "deleted.db").is_file()
    assert sorted(p.name for p in (out / "guides").iterdir()) == ["fix.md", "implement.md"]
    assert (out / "guides" / "implement.md").read_text(encoding="utf-8") == "Local rule.\n"

    dest = tmp_path / "dest"
    dest.mkdir()
    tm(dest, "restore", str(out))

    nodes = "SELECT id, kind, status FROM nodes ORDER BY id"
    assert table(dest, Store.deleted, nodes) == table(source, Store.deleted, nodes)
    assert table(dest, Store.deleted, nodes)
    held = "SELECT spec_id, from_store, by, why FROM deletions"
    assert table(dest, Store.deleted, held) == table(source, Store.deleted, held)
    assert guide_file(dest, "implement").read_text(encoding="utf-8") == "Local rule.\n"
    assert guide_file(dest, "fix").read_text(encoding="utf-8") == "Another.\n"
    assert [(c, t, a, json.loads(p)["why"]) for c, t, a, p in guide_events(dest)] == [
        ("guide_add", "guide:fix", "tm", "restored"),
        ("guide_add", "guide:implement", "tm", "restored"),
    ]


def test_a_restore_of_an_export_holding_the_guide_spec_writes_guide_files(tmp_path: Path) -> None:
    source = estate(tmp_path / "source")
    tm(source, "spec", "add", "Guide", "--slug", "G")
    tm(source, "section", "set", "G:implement", "Implement rule.")
    tm(source, "section", "set", "G:Fix Rules", "Fix rule.")
    tm(source, "plan", "add", "Child", "--spec", "G", "--slug", "P")
    tm(source, "task", "add", "Task", "--plan", "G-P", "--slug", "T")
    out = tmp_path / "out"
    tm(source, "export", str(out))
    held = json.loads((out / "_spec-G.json").read_text(encoding="utf-8"))
    held["spec"]["id"] = "guide"
    (out / "_spec-G.json").unlink()
    owned = json.loads((out / "G-P.json").read_text(encoding="utf-8"))
    owned["spec"]["id"] = "guide"
    (out / "G-P.json").write_text(json.dumps(owned), encoding="utf-8")
    (out / "_spec-guide.json").write_text(json.dumps(held), encoding="utf-8")
    (out / "_format.json").write_text(
        json.dumps({"format": "tm-lifecycle", "version": 9}), encoding="utf-8"
    )

    dest = tmp_path / "dest"
    dest.mkdir()
    tm(dest, "restore", str(out))

    assert guide_file(dest, "implement").read_text(encoding="utf-8") == "Implement rule."
    assert guide_file(dest, "fix-rules").read_text(encoding="utf-8") == "Fix rule."
    assert sorted((c, t, a, json.loads(p)["why"]) for c, t, a, p in guide_events(dest)) == [
        ("guide_add", "guide:fix-rules", "tm", "restored"),
        ("guide_add", "guide:implement", "tm", "restored"),
    ]
    assert table(dest, Store.hot, "SELECT id FROM nodes WHERE id = 'guide'") == []
    assert table(dest, Store.hot, "SELECT id FROM nodes WHERE kind = 'plan'") == [("G-P",)]
    assert table(dest, Store.hot, "SELECT 1 FROM node_relations WHERE target_id = 'G-P'") == []


def _hot(root: Path, slug: str) -> None:
    spec(root, slug)


def _archived(root: Path, slug: str) -> None:
    spec(root, slug)
    abandon(root, slug)
    tm(root, "spec", "archive", slug)


@pytest.mark.parametrize(
    ("make", "store"),
    [(_hot, Store.hot), (_archived, Store.archive), (deleted, Store.deleted)],
    ids=["hot", "archive", "deleted"],
)
def test_restore_refuses_a_node_clashing_in_any_store_before_any_write(
    tmp_path: Path, make: object, store: Store
) -> None:
    source = estate(tmp_path / "source")
    deleted(source, "S")
    guide(source, "implement", "Local rule.\n")
    out = tmp_path / "out"
    tm(source, "export", str(out))

    dest = estate(tmp_path / "dest")
    make(dest, "S")  # type: ignore[operator]
    with closing(sqlite3.connect(stores.path(dest, store))) as conn:
        conn.execute("UPDATE nodes SET created_at = '2001-01-01 00:00:00' WHERE id = 'S'")
        conn.commit()
    before = table(dest, Store.hot, "SELECT id FROM nodes ORDER BY id")

    refused = run(dest, "restore", str(out))

    assert refused.exit_code == 1
    assert "'S' names a different node in the destination" in refused.output
    assert table(dest, Store.hot, "SELECT id FROM nodes ORDER BY id") == before
    assert not guide_file(dest, "implement").exists()
    assert guide_events(dest) == []


def test_restore_refuses_a_differing_guide_file_before_any_write(tmp_path: Path) -> None:
    source = estate(tmp_path / "source")
    spec(source, "S")
    guide(source, "implement", "Incoming.\n")
    out = tmp_path / "out"
    tm(source, "export", str(out))

    dest = estate(tmp_path / "dest")
    guide(dest, "implement", "Held.\n")

    refused = run(dest, "restore", str(out))

    assert refused.exit_code == 1
    assert "guide 'implement' differs from the file in the destination" in refused.output
    assert guide_file(dest, "implement").read_text(encoding="utf-8") == "Held.\n"
    assert table(dest, Store.hot, "SELECT id FROM nodes WHERE id = 'S'") == []
    assert len(guide_events(dest)) == 1


def test_restore_keeps_a_guide_file_the_destination_holds_alike(tmp_path: Path) -> None:
    source = estate(tmp_path / "source")
    guide(source, "implement", "Same.\n")
    out = tmp_path / "out"
    tm(source, "export", str(out))
    dest = estate(tmp_path / "dest")
    guide(dest, "implement", "Same.\n")

    tm(dest, "restore", str(out))

    assert len(guide_events(dest)) == 1


def test_restore_refuses_a_guide_file_named_for_no_role(tmp_path: Path) -> None:
    source = estate(tmp_path / "source")
    guide(source, "implement", "Rule.\n")
    out = tmp_path / "out"
    tm(source, "export", str(out))
    (out / "guides" / "add.md").write_text("x", encoding="utf-8")
    dest = estate(tmp_path / "dest")

    refused = run(dest, "restore", str(out))

    assert refused.exit_code == 1
    assert "'add' is not a guide role" in refused.output
    assert not guide_file(dest, "implement").exists()


def test_a_second_export_into_the_same_directory_drops_a_removed_roles_file(
    tmp_path: Path,
) -> None:
    source = estate(tmp_path / "source")
    deleted(source, "S")
    guide(source, "implement", "One.\n")
    guide(source, "fix", "Two.\n")
    out = tmp_path / "out"
    tm(source, "export", str(out))
    assert (out / "guides" / "fix.md").is_file()

    tm(source, "guide", "remove", "fix", "--why", "R", "--by", "me")
    tm(source, "export", str(out))
    assert sorted(p.name for p in (out / "guides").iterdir()) == ["implement.md"]

    other = estate(tmp_path / "other")
    tm(other, "export", str(out))
    assert not (out / "deleted.db").exists()
    assert not (out / "guides").exists()
