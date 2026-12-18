import contextlib
import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.engine import guides

runner = CliRunner()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    res = runner.invoke(app, ["init", "-C", str(tmp_path)])
    assert res.exit_code == 0, res.output
    return tmp_path


def _text(root: Path, content: str) -> Path:
    path = root / "incoming.md"
    path.write_text(content, encoding="utf-8")
    return path


def _guide(root: Path, *args: str, env: dict[str, str] | None = None):
    return runner.invoke(app, ["guide", *args, "-C", str(root)], env=env)


def _write(root: Path, verb: str, role: str, content: str = "x", by: str = "B", why: str = "W"):
    args = [verb, role, "--why", why, "--by", by]
    if verb != "remove":
        args += ["--file", str(_text(root, content))]
    return _guide(root, *args)


def _events(root: Path) -> list[tuple[str, str, str, dict[str, object]]]:
    with contextlib.closing(sqlite3.connect(root / ".taskmanager" / "audit.db")) as conn:
        rows = conn.execute(
            "SELECT command, target_id, actor_id, payload_json FROM ledger_events "
            "WHERE command LIKE 'guide_%' ORDER BY id"
        ).fetchall()
    return [(c, t, a, json.loads(p)) for c, t, a, p in rows]


def _file(root: Path, role: str) -> Path:
    return root / ".taskmanager" / "guides" / f"{role}.md"


def test_guide_add_writes_the_file_and_its_event(root: Path) -> None:
    res = _write(root, "add", "implement", "Local rule.\n")
    assert res.exit_code == 0, res.output
    assert _file(root, "implement").read_text(encoding="utf-8") == "Local rule.\n"
    assert _events(root) == [
        (
            "guide_add",
            "guide:implement",
            "B",
            {"role": "implement", "why": "W", "text": "Local rule.\n"},
        )
    ]
    assert not _file(root, "implement").with_name("implement.md.tmp").exists()


def test_guide_edit_and_remove_write_their_events(root: Path) -> None:
    _write(root, "add", "implement", "one")
    assert _write(root, "edit", "implement", "two", why="E").exit_code == 0
    assert _file(root, "implement").read_text(encoding="utf-8") == "two"
    assert _write(root, "remove", "implement", why="R").exit_code == 0
    assert not _file(root, "implement").exists()
    assert [(c, p["text"]) for c, _, _, p in _events(root)] == [
        ("guide_add", "one"),
        ("guide_edit", "two"),
        ("guide_remove", None),
    ]


def test_guide_by_falls_back_to_tm_session(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _text(root, "x")
    monkeypatch.delenv("TM_SESSION", raising=False)
    refused = _guide(root, "add", "frontend", "--file", str(path), "--why", "W")
    assert refused.exit_code == 1 and "--by" in refused.output
    assert not _file(root, "frontend").exists() and _events(root) == []
    env = {"TM_SESSION": "session-1"}
    res = _guide(root, "add", "frontend", "--file", str(path), "--why", "W", env=env)
    assert res.exit_code == 0, res.output
    assert _events(root)[0][2] == "session-1"


@pytest.mark.parametrize(
    ("verb", "role", "setup", "cause"),
    [
        ("add", "Bad_Role", False, "not a guide role"),
        ("add", "1st", False, "not a guide role"),
        ("add", "add", False, "verb"),
        ("add", "edit", False, "verb"),
        ("add", "remove", False, "verb"),
        ("add", "implement", True, "already has a file"),
        ("edit", "implement", False, "has no file"),
        ("remove", "implement", False, "has no file"),
    ],
)
def test_each_refused_guide_write_writes_nothing(
    root: Path, verb: str, role: str, setup: bool, cause: str
) -> None:
    if setup:
        _write(root, "add", role, "kept")
    before = _events(root)
    res = _write(root, verb, role, "other")
    assert res.exit_code == 1 and cause in res.output
    assert _events(root) == before
    assert not _file(root, role).exists() or _file(root, role).read_text(encoding="utf-8") == "kept"
    assert not list((root / ".taskmanager").glob("guides/*.tmp"))


def test_an_unreadable_file_is_refused_with_nothing_written(root: Path) -> None:
    for name, data in (("missing.md", None), ("binary.md", b"\xff\xfe")):
        path = root / name
        if data is not None:
            path.write_bytes(data)
        res = _guide(root, "add", "implement", "--file", str(path), "--why", "W", "--by", "B")
        assert res.exit_code == 1 and "cannot read" in res.output
    assert not _file(root, "implement").exists() and _events(root) == []


def test_a_failed_event_insert_writes_no_file(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(root, "add", "implement", "kept")

    def failing() -> str:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(guides, "to_db_timestamp", failing)
    with pytest.raises(sqlite3.OperationalError):
        guides.write(root, "implement", "lost", "B", "W", "edit")
    with pytest.raises(sqlite3.OperationalError):
        guides.write(root, "fresh", "lost", "B", "W", "add")
    assert _file(root, "implement").read_text(encoding="utf-8") == "kept"
    assert not _file(root, "fresh").exists()
    assert not list((root / ".taskmanager").glob("guides/*.tmp"))
    assert len(_events(root)) == 1


def test_a_failed_insert_exits_one_through_the_cli(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_a: object, **_k: object) -> None:
        raise guides.GuideError("audit.db refused the event")

    monkeypatch.setattr(guides, "write", failing)
    res = _write(root, "add", "implement")
    assert res.exit_code == 1 and "audit.db refused the event" in res.output


def test_guide_topic_prints_the_builtin_text_then_the_codegraph_block_then_the_file(
    root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    bin_dir = tmp_path_factory.mktemp("bin")
    shim = bin_dir / "codegraph"
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    _write(root, "add", "implement", "Local rule: ask first.\n")
    full = _guide(root, "implement").output.split("\n\n---\n\n")
    assert len(full) == 3 and full[2] == "Local rule: ask first.\n"
    assert "codegraph" in full[1]
    builtin = _guide(root, "implement", "--builtin").output.split("\n\n---\n\n")
    assert len(builtin) == 2 and builtin[0] == full[0] and "Local rule" not in builtin[1]
    assert _guide(root, "implement", "--project").output == "Local rule: ask first.\n"
    assert _guide(root, "nope").exit_code != 0
    flagged = runner.invoke(app, ["guide", "--builtin", "implement", "--path", str(root)])
    assert flagged.exit_code == 0 and "Local rule" not in flagged.output


def test_guide_help_names_the_verbs(root: Path) -> None:
    res = runner.invoke(app, ["guide", "--help"])
    assert res.exit_code == 0
    for verb in ("add", "edit", "remove"):
        assert verb in res.output


def test_guide_lists_each_topic_with_its_project_addendum_and_each_project_topic(
    root: Path,
) -> None:
    plain = _guide(root).output
    assert "implement:" in plain and "project addendum" not in plain
    _write(root, "add", "implement", "a", by="alice")
    _write(root, "add", "frontend", "b", by="bob")
    _write(root, "add", "stale", "c", by="carol")
    _write(root, "remove", "stale", by="carol")
    listed = {ln.split(":")[0]: ln for ln in _guide(root).output.splitlines()}
    assert "(+ project addendum)" in listed["implement"]
    assert "last written by alice at " in listed["implement"]
    assert "frontend: (project topic) [last written by bob at " in listed["frontend"]
    assert "stale" not in listed and "project addendum" not in listed["fix"]


def test_guides_history_reads_each_roles_events_oldest_first(root: Path) -> None:
    _write(root, "add", "implement", "one", by="a", why="first")
    _write(root, "add", "fix", "f", by="c", why="other")
    _write(root, "edit", "implement", "two", by="b", why="second")
    _write(root, "remove", "implement", by="c", why="gone")
    with DatabaseManager(root / ".taskmanager") as db:
        found = guides.history(LedgerRepository(db))
    assert set(found) == {"implement", "fix"}
    got = found["implement"]
    assert [(w.verb, w.by, w.why, w.text) for w in got] == [
        ("add", "a", "first", "one"),
        ("edit", "b", "second", "two"),
        ("remove", "c", "gone", None),
    ]
    assert [w.id for w in got] == sorted(w.id for w in got)
    assert got[0].at <= got[1].at <= got[2].at


def test_roles_and_reads_skip_what_is_not_a_role(root: Path) -> None:
    assert guides.roles(root) == []
    assert guides.read(root, "implement") is None
    _write(root, "add", "zeta", "z")
    _write(root, "add", "alpha", "a")
    (_file(root, "alpha").parent / "Bad Name.md").write_text("x", encoding="utf-8")
    (_file(root, "alpha").parent / "dir.md").mkdir()
    assert guides.roles(root) == ["alpha", "zeta"]
    assert guides.read(root, "alpha") == "a"
    assert guides.read(root, "../state") is None


def test_section_keys_map_to_roles() -> None:
    assert guides.roles_for_keys(["Implement", "Fix_Round", "2nd", "add", "implement"]) == {
        "Implement": "implement",
        "Fix_Round": "fix-round",
        "2nd": "topic-2nd",
        "add": "topic-add",
        "implement": "implement-2",
    }
    assert guides.roles_for_keys(["a.b", "a-b", "a b"]) == {
        "a.b": "a-b",
        "a-b": "a-b-2",
        "a b": "a-b-3",
    }
    assert guides.role_for_key("", ["topic-"]) == "topic--2"


def test_the_id_guide_is_refused_as_a_new_node_and_by_import(root: Path) -> None:
    res = runner.invoke(app, ["spec", "add", "Project guide", "--slug", "guide", "-C", str(root)])
    assert res.exit_code == 1 and "project guide" in res.output
    doc = root / "spec.json"
    doc.write_text(
        json.dumps({"spec": {"id": "guide", "title": "Project guide"}}), encoding="utf-8"
    )
    imported = runner.invoke(app, ["import", "--file", str(doc), "-C", str(root)])
    assert imported.exit_code == 1 and "project guide" in imported.output
    shown = runner.invoke(app, ["spec", "get", "guide", "-C", str(root)])
    assert shown.exit_code != 0
