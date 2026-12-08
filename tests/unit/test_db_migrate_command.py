import hashlib
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_migrate_running_jobs import hold, runner_of
from test_state_migration import (
    _as_migrated,
    _build_v2_seeded_estate,
    _raw_rows,
    _user_version,
)
from test_state_migration_10 import schema_9_estate
from test_state_migration_12 import schema_11_estate

from taskmanager.cli.main import main
from taskmanager.core.status import IN_STEP
from taskmanager.db import connection
from taskmanager.db.schema import STATE_MIGRATIONS, STATE_SCHEMA_VERSION
from taskmanager.engine.config import ConfigStore


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dump(db: Path) -> list[str]:
    # The backup API rewrites header fields on its copy, so the file's bytes are not the measure.
    conn = sqlite3.connect(db)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def _tm(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int | str | None, str]:
    monkeypatch.setattr(sys, "argv", ["tm", *argv])
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        main()
    out, err = capsys.readouterr()
    code = exited.value.code
    # Success speaks on stdout, a refusal on stderr, and neither writes to the other stream.
    said, silent = (out, err) if code == 0 else (err, out)
    assert silent == ""
    return code, " ".join(said.split())


def _v2_estate(root: Path) -> Path:
    _build_v2_seeded_estate(root / ".taskmanager")
    # The seed fills every column, so a node outside a step holds a claimed_from that read_graph
    # refuses.
    steps = ", ".join(f"'{s.value}'" for s in IN_STEP)
    with sqlite3.connect(root / ".taskmanager" / "state.db") as conn:
        conn.execute(f"UPDATE nodes SET claimed_from = NULL WHERE status NOT IN ({steps})")
    return root


def test_migrate_schema_2_estate_backs_it_up_then_keeps_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v2_estate = _v2_estate(tmp_path)
    state_db = v2_estate / ".taskmanager" / "state.db"
    backup = v2_estate / ".taskmanager" / "state.db.schema2.bak"
    before_dump = _dump(state_db)
    before_rows = _raw_rows(state_db)

    code, out = _tm(["db", "migrate", "-C", str(v2_estate)], monkeypatch, capsys)

    assert code == 0
    assert out == (
        f"Migrated state.db from schema 2 to {STATE_SCHEMA_VERSION}; the schema-2 copy is {backup}"
    )
    assert _user_version(backup) == 2
    assert _dump(backup) == before_dump
    assert _raw_rows(backup) == before_rows
    assert _user_version(state_db) == STATE_SCHEMA_VERSION
    assert _raw_rows(state_db) == _as_migrated(before_rows)
    assert all(before_rows.values())


def test_migrate_a_current_estate_says_so_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v2_estate = _v2_estate(tmp_path)
    state_db = v2_estate / ".taskmanager" / "state.db"
    backup = v2_estate / ".taskmanager" / "state.db.schema2.bak"
    assert _tm(["db", "migrate", "-C", str(v2_estate)], monkeypatch, capsys)[0] == 0
    migrated, backed_up = _sha256(state_db.read_bytes()), _sha256(backup.read_bytes())

    code, out = _tm(["db", "migrate", "-C", str(v2_estate)], monkeypatch, capsys)

    assert code == 0
    assert out == f"state.db is current at schema {STATE_SCHEMA_VERSION}: nothing to migrate"
    assert _sha256(state_db.read_bytes()) == migrated
    assert _sha256(backup.read_bytes()) == backed_up
    assert sorted(p.name for p in state_db.parent.iterdir()) == ["state.db", backup.name]


def test_migrate_lists_each_refused_row_of_an_open_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "estate"
    root.mkdir()
    for argv in (
        ["init"],
        ["spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix"],
        ["plan", "add", "P", "--spec", "S1", "--slug", "P1"],
        ["task", "add", "T", "--plan", "S1-P1", "--slug", "t"],
    ):
        assert _tm([*argv, "-C", str(root)], monkeypatch, capsys)[0] == 0
    with sqlite3.connect(root / ".taskmanager" / "state.db") as conn:
        conn.execute(
            "INSERT INTO node_verifications (node_id, verification_type, target_path,"
            " expected_pattern) VALUES ('S1-P1-t', 'test_command', 'lbl', 'echo $(pwd)')"
        )

    code, out = _tm(["db", "migrate", "-C", str(root)], monkeypatch, capsys)

    assert code == 0
    assert out == (
        f"state.db is current at schema {STATE_SCHEMA_VERSION}: nothing to migrate "
        "S1-P1-t: row rule: lbl: holds a command substitution other than $(mktemp -d): $(pwd)"
    )


def test_migrate_across_schema_12_raises_verify_timeout_and_lists_refused_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_db = schema_11_estate(tmp_path)
    (tmp_path / ".taskmanager" / "config.yaml").unlink()
    with sqlite3.connect(state_db) as conn:
        conn.executemany(
            "INSERT INTO node_verifications (node_id, verification_type, target_path,"
            " expected_pattern) VALUES ('T', 'test_command', ?, ?)",
            [("long", "timeout 500 make long"), ("lbl", "echo $(pwd)")],
        )
    conn.close()
    refused = (
        "T: row rule: unit: names a test path outside its task's declared_files: tests/a.py "
        "T: row rule: plain: names a test path outside its task's declared_files: tests/b.py "
        "T: row rule: lbl: holds a command substitution other than $(mktemp -d): $(pwd)"
    )

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)
    again = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 0
    assert "verify_timeout: set to 500, the largest timeout taken out of a row" in out
    assert refused in out
    assert again == (
        0,
        f"state.db is current at schema {STATE_SCHEMA_VERSION}: nothing to migrate {refused}",
    )


def test_migrate_without_state_db_refuses_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".taskmanager").mkdir()

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 1
    assert out == f"Error: TaskManager is not initialized in {tmp_path}. Run 'tm init' first."
    assert not any((tmp_path / ".taskmanager").iterdir())


def test_migrate_an_empty_state_db_refuses_and_leaves_it_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_db = tmp_path / ".taskmanager" / "state.db"
    state_db.parent.mkdir()
    state_db.touch()

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 1
    assert out == f"Error: TaskManager is not initialized in {tmp_path}. Run 'tm init' first."
    assert state_db.read_bytes() == b""
    assert [p.name for p in state_db.parent.iterdir()] == ["state.db"]


def test_migrate_help_names_the_backup_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _tm(["db", "migrate", "--help"], monkeypatch, capsys)

    assert code == 0
    assert ".taskmanager/state.db.schema<n>.bak" in out


def _lease(state_db: Path, node_id: str, agent: str, ttl: int | None, beat: datetime) -> None:
    conn = sqlite3.connect(state_db)
    try:
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, branch_name, last_heartbeat, "
            "ttl_seconds, token) VALUES (?, ?, 's1', ?, ?, ?, ?)",
            (node_id, agent, f"tm/{node_id}", beat.isoformat(), ttl, f"tok-{node_id}"),
        )
        conn.commit()
    finally:
        conn.close()


def _migrated(root: Path) -> str:
    backup = root / ".taskmanager" / "state.db.schema2.bak"
    return (
        f"Migrated state.db from schema 2 to {STATE_SCHEMA_VERSION}; the schema-2 copy is {backup}"
    )


@pytest.mark.parametrize(
    ("held", "kept"),
    [
        (
            [("T01", "implementer-1", 300)],
            " Kept the lease of T01 (implementer-1): its step closes with this tm",
        ),
        (
            [("T01", "implementer-1", 300), ("T02", "lander", None)],
            " Kept the leases of T01 (implementer-1), T02 (lander): their steps close with this tm",
        ),
        ([], ""),
    ],
    ids=["one", "two", "none"],
)
def test_migrate_with_leases_live_names_each_it_kept_and_skips_a_lapsed_one(
    held: list[tuple[str, str, int | None]],
    kept: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    v2_estate = _v2_estate(tmp_path)
    state_db = v2_estate / ".taskmanager" / "state.db"
    now = datetime.now(tz=UTC)
    for node_id, agent, ttl in held:
        _lease(state_db, node_id, agent, ttl, now - timedelta(days=1 if ttl is None else 0))
    _lease(state_db, "T03", "gone", 300, now - timedelta(hours=1))

    code, out = _tm(["db", "migrate", "-C", str(v2_estate)], monkeypatch, capsys)

    assert code == 0
    assert out == _migrated(v2_estate) + kept
    assert _user_version(state_db) == STATE_SCHEMA_VERSION
    # Nothing migrated, so nothing was kept.
    assert _tm(["db", "migrate", "-C", str(v2_estate)], monkeypatch, capsys) == (
        0,
        f"state.db is current at schema {STATE_SCHEMA_VERSION}: nothing to migrate",
    )


def test_migrate_that_fails_and_rolls_back_names_no_kept_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    v2_estate = _v2_estate(tmp_path)
    state_db = v2_estate / ".taskmanager" / "state.db"
    _lease(state_db, "T01", "implementer-1", 300, datetime.now(tz=UTC))
    before = _dump(state_db)

    def failing(conn: sqlite3.Connection) -> None:
        raise RuntimeError("the last step failed")

    monkeypatch.setattr(connection, "STATE_SCHEMA_VERSION", STATE_SCHEMA_VERSION + 1)
    monkeypatch.setitem(STATE_MIGRATIONS, STATE_SCHEMA_VERSION + 1, failing)
    monkeypatch.setattr(sys, "argv", ["tm", "db", "migrate", "-C", str(v2_estate)])
    capsys.readouterr()

    with pytest.raises(RuntimeError, match="the last step failed"):
        main()

    out, err = capsys.readouterr()
    assert "Kept" not in out + err
    assert _dump(state_db) == before


_CLAUDE_CONFIG = (
    "# Routed by hand\n"
    "models:\n"
    "    default: claude-sonnet-5-5\n"
    "    merge: claude-haiku-4-5-20251001\n"
    "    strong: [claude-opus-5-5, claude-fable-5-1, gpt-6.1-sol]\n"
    "worktree_dir: ../wt\n"
    "name: claude-sonnet-5-5\n"
)


def test_migrate_across_schema_10_rewrites_config_models_into_tiers_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    schema_9_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(_CLAUDE_CONFIG, encoding="utf-8")

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 0
    backup = tmp_path / ".taskmanager" / "state.db.schema9.bak"
    assert out == (
        f"Migrated state.db from schema 9 to {STATE_SCHEMA_VERSION}; the schema-9 copy is "
        f"{backup} "
        "Rewrote models.default, models.merge, models.strong in config.yaml from Claude ids "
        "into tiers"
    )
    assert yaml.safe_load(config.read_text(encoding="utf-8")) == {
        "models": {"default": "standard", "merge": "light", "strong": ["strong", "gpt-6.1-sol"]},
        "worktree_dir": "../wt",
        "name": "claude-sonnet-5-5",
    }


@pytest.mark.parametrize(
    "stored",
    [
        "# Routed by hand\nworktree_dir: ../wt\n",
        "# Routed by hand\nmodels:\n    default: gpt-6.1-sol\n    strong: [strong, opus]\n",
    ],
    ids=["no models", "no claude id"],
)
def test_migrate_across_schema_10_leaves_a_config_without_claude_ids_byte_identical(
    stored: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    schema_9_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(stored, encoding="utf-8")
    before = _sha256(config.read_bytes())

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 0
    assert "config.yaml" not in out
    assert _sha256(config.read_bytes()) == before


def test_migrate_past_schema_10_keeps_a_claude_id_config_set_since_as_a_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    schema_9_estate(tmp_path)
    assert _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)[0] == 0
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(_CLAUDE_CONFIG, encoding="utf-8")
    monkeypatch.setattr(connection, "STATE_SCHEMA_VERSION", STATE_SCHEMA_VERSION + 1)
    monkeypatch.setitem(STATE_MIGRATIONS, STATE_SCHEMA_VERSION + 1, "")

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 0
    assert out.startswith(f"Migrated state.db from schema {STATE_SCHEMA_VERSION} to")
    assert "config.yaml" not in out
    assert config.read_text(encoding="utf-8") == _CLAUDE_CONFIG


def test_migrate_rerun_after_a_failed_config_write_rewrites_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    schema_9_estate(tmp_path)
    state_db = tmp_path / ".taskmanager" / "state.db"
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(_CLAUDE_CONFIG, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["tm", "db", "migrate", "-C", str(tmp_path)])

    def full_disk(self: ConfigStore, flat: dict[str, Any]) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as failing, pytest.raises(OSError, match="No space left"):
        failing.setattr(ConfigStore, "_write", full_disk)
        main()

    assert _user_version(state_db) == 9
    assert config.read_text(encoding="utf-8") == _CLAUDE_CONFIG

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 0
    assert out.endswith(
        "Rewrote models.default, models.merge, models.strong in config.yaml from Claude ids "
        "into tiers"
    )
    assert _user_version(state_db) == STATE_SCHEMA_VERSION
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["models"] == {
        "default": "standard",
        "merge": "light",
        "strong": ["strong", "gpt-6.1-sol"],
    }


def test_migrate_refused_by_a_running_job_leaves_the_config_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    schema_9_estate(tmp_path)
    state_db = tmp_path / ".taskmanager" / "state.db"
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(_CLAUDE_CONFIG, encoding="utf-8")
    before = _sha256(config.read_bytes())

    with runner_of("J1") as child:
        hold(state_db, "J1", "ONE", child.pid)

        code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 1
    assert out.startswith(f"state.db was not migrated: job J1 (land of ONE, pid {child.pid})")
    assert _sha256(config.read_bytes()) == before
    assert _user_version(state_db) == 9


def test_migrate_with_an_unreadable_config_refuses_before_changing_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    schema_9_estate(tmp_path)
    state_db = tmp_path / ".taskmanager" / "state.db"
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text("models: [\n", encoding="utf-8")
    before = _dump(state_db)

    code, out = _tm(["db", "migrate", "-C", str(tmp_path)], monkeypatch, capsys)

    assert code == 1
    assert out == f"{config} is not valid YAML"
    assert _dump(state_db) == before
    assert _user_version(state_db) == 9
    assert not (tmp_path / ".taskmanager" / "state.db.schema9.bak").exists()


def test_config_rewrite_reads_and_writes_under_the_config_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".taskmanager").mkdir()
    (tmp_path / ".taskmanager" / "config.yaml").write_text(_CLAUDE_CONFIG, encoding="utf-8")
    store = ConfigStore(tmp_path)
    held: list[bool] = []
    seen: list[str] = []
    locked, read, write = ConfigStore._locked, ConfigStore.read, ConfigStore._write

    @contextmanager
    def spy_locked(self: ConfigStore) -> Iterator[None]:
        with locked(self):
            held.append(True)
            yield
            held.pop()

    def spy_read(self: ConfigStore) -> dict[str, Any]:
        seen.append(f"read locked={bool(held)}")
        return read(self)

    def spy_write(self: ConfigStore, flat: dict[str, Any]) -> None:
        seen.append(f"write locked={bool(held)}")
        write(self, flat)

    monkeypatch.setattr(ConfigStore, "_locked", spy_locked)
    monkeypatch.setattr(ConfigStore, "read", spy_read)
    monkeypatch.setattr(ConfigStore, "_write", spy_write)

    assert store.claude_ids_as_tiers() == ["models.default", "models.merge", "models.strong"]
    assert seen == ["read locked=True", "write locked=True"]
