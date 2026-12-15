import fcntl
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from support.closing import closed_with_test
from support.schemas import (
    before_schema_18,
    before_schema_19,
    before_schema_20,
    before_schema_21,
    migrated_through_every_step,
    pre_registry,
)
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType, VerificationType
from taskmanager.core.models import Node, NodeRelation, NodeVerification
from taskmanager.core.status import Status
from taskmanager.db import strip
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import STATE_MIGRATIONS
from taskmanager.db.strip import LIMIT_CAP, rewrite_stored, strip_command, strip_rows
from taskmanager.engine import config as config_module
from taskmanager.engine.archive import archive_path, archive_spec
from taskmanager.engine.config import ConfigStore

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "state_v1.sql"
runner = CliRunner()

WRAPPER = "systemd-run --user --scope --quiet -p MemoryMax=4G -p MemorySwapMax=0"
WRAPPED = f'd=$(mktemp -d) && cd "$d" && timeout 240 {WRAPPER} uv run pytest -q tests/a.py'
STRIPPED = 'd=$(mktemp -d) && cd "$d" && uv run pytest -q tests/a.py'
PLAIN = "uv run pytest -q tests/b.py"
GATE = {
    "command": "systemd-run --user --scope make test",
    "failing_pattern": r"^(FAIL \S+)$",
    "timeout": 3600,
}
CONFIG = {"verify_timeout": 1200, "repos": {"core": {"gates": {"main": GATE}}}}
MIGRATED_GATE = {**GATE, "command": "make test", "timeout": 600}
MIGRATED_CONFIG = {
    "run_wrapper": WRAPPER,
    "verify_timeout": 600,
    "verify_budget": 600,
    "repos": {"core": {"gates": {"main": MIGRATED_GATE}}},
}
LEASE = (
    "H",
    "agent-h",
    "s",
    None,
    "/wt/H",
    "tm/H",
    "2030-01-01 00:00:00",
    datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S"),
    3600,
    "implement",
    None,
    "strong",
    "token-h",
)


def tm(*args: str) -> str:
    done = runner.invoke(app, list(args))
    assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    return done.output


def rows(db_file: Path, query: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_file)
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


COMMANDS = (
    "SELECT node_id, target_path, expected_pattern FROM node_verifications "
    "WHERE verification_type = 'test_command' ORDER BY id"
)


@pytest.mark.parametrize(
    ("command", "kept", "removed"),
    [
        (WRAPPED, STRIPPED, ["timeout 240", WRAPPER]),
        ("timeout -s KILL --kill-after=5 60s make", "make", ["timeout -s KILL --kill-after=5 60s"]),
        (
            "systemd-run --user --slice=x.slice -pMemoryMax=1G timeout 30 pytest",
            "pytest",
            ["systemd-run --user --slice=x.slice -pMemoryMax=1G", "timeout 30"],
        ),
        ("pytest --timeout 30 tests/a.py | tail -n 40", None, []),
        (
            "systemd-run --user --scope -q pytest",
            "pytest",
            ["systemd-run --user --scope -q"],
        ),
        (
            "systemd-run --user --scope --unit=x pytest",
            "pytest",
            ["systemd-run --user --scope --unit=x"],
        ),
        (
            "systemd-run --user --scope -p MemoryMax=4G -E FOO=1 pytest",
            "pytest",
            ["systemd-run --user --scope -p MemoryMax=4G -E FOO=1"],
        ),
        (
            "cd d && systemd-run --unit x -qGu y -p 'Description=a b' -- pytest -q && echo ok",
            "cd d && pytest -q && echo ok",
            ["systemd-run --unit x -qGu y -p 'Description=a b' --"],
        ),
        (
            "systemd-run -qpMemoryMax=1G --slice-inherit make",
            "make",
            ["systemd-run -qpMemoryMax=1G --slice-inherit"],
        ),
        ("systemd-run --user -- -named-so make", "-named-so make", ["systemd-run --user --"]),
    ],
)
def test_strip_command_takes_out_each_timeout_and_systemd_run_sequence_and_nothing_else(
    command: str, kept: str | None, removed: list[str]
) -> None:
    assert strip_command(command) == (kept or command, removed)


HEREDOC_BODY = "import os\nos.system(cmd)  # under timeout 30 and systemd-run --scope\nPY"
HEREDOC = f"timeout 60 true && python3 - <<'PY'\n{HEREDOC_BODY}\n) && systemd-run --user true"
HEREDOC_STRIPPED = f"true && python3 - <<'PY'\n{HEREDOC_BODY}\n) && true"


def test_a_timeout_inside_a_quoted_heredoc_body_stays_in_the_row(estate: Path) -> None:
    state_db = estate / ".taskmanager" / "state.db"
    conn = sqlite3.connect(state_db)
    try:
        conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('T', 'task', 'T')")
        conn.execute(
            "INSERT INTO node_verifications (node_id, verification_type, target_path, "
            "expected_pattern) VALUES ('T', 'test_command', 'unit', ?)",
            (HEREDOC,),
        )
        migrated = strip_rows(conn).lines
        conn.commit()
    finally:
        conn.close()
    restored = rewrite_stored([("T test_command unit", HEREDOC)])

    assert strip_command(HEREDOC) == (HEREDOC_STRIPPED, ["timeout 60", "systemd-run --user"])
    assert rows(state_db, COMMANDS) == [("T", "unit", HEREDOC_STRIPPED)]
    assert restored.rows == [HEREDOC_STRIPPED]
    assert (
        migrated
        == restored.lines
        == ["T test_command unit: removed `timeout 60`, `systemd-run --user`"]
    )


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'X' |\ntimeout 30 true\nX\nbash",
        "cat <<'X' | busybox ash\ntimeout 30 true\nX",
        "command . /dev/stdin <<'X'\ntimeout 30 true\nX",
        "bash -s 'a\nb' <<'X'\ntimeout 30 true\nX",
        "cat > s.sh <<'X'\ntimeout 30 true\nX\nbash s.sh",
        "exec > s.sh\ncat <<'X'\ntimeout 30 true\nX",
        "exec 3>s.sh; cat <<'X' >&3\ntimeout 30 true\nX",
        "cat <<'X' 1>&3\ntimeout 30 true\nX",
        "exec > s.sh\npython3 - <<'X'\ntimeout 30 true\nX",
        *(
            f"python3 - <<'X'\ntimeout 30 true\nX\n{runs}"
            for runs in (
                "bash s.sh",
                "uv run bash s.sh",
                "chmod +x s.sh && ./s.sh",
                '"$SHELL" s.sh',
                "source s.sh",
                ". ./s.sh",
                "eval x",
            )
        ),
    ],
)
def test_a_timeout_in_a_body_a_shell_may_read_is_stripped(command: str) -> None:
    assert strip_command(command) == (command.replace("timeout 30 ", ""), ["timeout 30"])


def test_a_run_wrapper_already_set_is_kept() -> None:
    done = rewrite_stored([("r", WRAPPED)], {"run_wrapper": "nice"})

    assert (done.rows, done.document) == (
        [STRIPPED],
        {"run_wrapper": "nice", "verify_timeout": 240},
    )
    assert done.lines == [
        f"r: removed `timeout 240`, `{WRAPPER}`",
        "verify_timeout: set to 240, the largest timeout taken out of a row",
    ]


@pytest.mark.parametrize(
    ("commands", "seconds"),
    [
        (["timeout -k 10 60s make"], 60),
        (["timeout --kill-after=5 60 make"], 60),
        (["timeout -s KILL 2m make"], 120),
        (["timeout 1h make"], 3600),
        (["timeout 1d make"], 86400),
        (["timeout 0.1h make"], 360),
        (["timeout 1.5 make"], 2),
        (["timeout 30 make a && timeout 1.5m make b && timeout 45 make c"], 90),
        ([f"timeout 10 {WRAPPER} make"], 10),
        ([WRAPPER + " make", PLAIN], None),
    ],
)
def test_a_stripped_timeouts_seconds_come_from_its_duration(
    commands: list[str], seconds: int | None
) -> None:
    named = [(f"r{at}", command) for at, command in enumerate(commands)]
    expected = [] if seconds is None else [("r0", seconds)]

    assert rewrite_stored(named).timeouts == expected
    assert rewrite_stored(named, {}).timeouts == expected


def test_a_stored_limit_is_never_lowered_and_a_stored_budget_caps_it() -> None:
    kept = rewrite_stored([("a", "timeout 90 make a")], {"verify_timeout": 120})
    budgeted = rewrite_stored(
        [("a", "timeout 500 make a"), ("b", "timeout 100 make b"), ("c", "timeout 5m make c")],
        {"verify_budget": 200},
        timeouts=[("x", 250)],
    )
    capped = rewrite_stored(
        [("a", "timeout 300 make a")], {"verify_timeout": 120, "verify_budget": 120}
    )
    unread = rewrite_stored([("a", "timeout 900 make a")], {"verify_timeout": "slow"})

    assert (kept.document, kept.lines) == (None, ["a: removed `timeout 90`"])
    assert budgeted.document == {"verify_budget": 200, "verify_timeout": 200}
    assert budgeted.lines[3:] == [
        "verify_timeout: set to 200, the largest timeout taken out of a row",
        "x: its timeout of 250 s is above verify_timeout 200",
        "a: its timeout of 500 s is above verify_timeout 200",
        "c: its timeout of 300 s is above verify_timeout 200",
    ]
    assert (capped.document, capped.lines) == (
        None,
        ["a: removed `timeout 300`", "a: its timeout of 300 s is above verify_timeout 120"],
    )
    assert (unread.document, unread.lines) == (None, ["a: removed `timeout 900`"])


def test_a_row_that_strips_to_another_row_of_its_node_is_deleted(estate: Path) -> None:
    state_db = estate / ".taskmanager" / "state.db"
    conn = sqlite3.connect(state_db)
    try:
        conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('T', 'task', 'T')")
        conn.executemany(
            "INSERT INTO node_verifications (node_id, verification_type, target_path, "
            "expected_pattern) VALUES ('T', 'test_command', 'unit', ?)",
            [(WRAPPED,), (STRIPPED,)],
        )
        lines = strip_rows(conn).lines
        conn.commit()
    finally:
        conn.close()

    assert rows(state_db, COMMANDS) == [("T", "unit", STRIPPED)]
    assert lines[-1] == "T test_command unit: deleted, the same row as another once stripped"


def schema_11_estate(root: Path) -> Path:
    """0.3.0's file carried through migrations 2 to 11, holding a live lease, a row that wraps
    its runner mid-command, one whose command is its label, and one with nothing to strip, beside
    a config.yaml whose gate wraps its command and whose limits are over the cap."""
    state_db = root / ".taskmanager" / "state.db"
    state_db.parent.mkdir(parents=True)
    conn = sqlite3.connect(state_db)
    try:
        # Each script commits on its own; the file is only read once it is closed.
        conn.execute("PRAGMA synchronous = OFF")
        conn.executescript(_FIXTURE.read_text(encoding="utf-8"))
        for version in range(2, 12):
            step = STATE_MIGRATIONS[version]
            if isinstance(step, str):
                conn.executescript(step)
            else:
                step(conn)
        for node_id, status in (("T", "READY"), ("H", "IMPLEMENTING")):
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status, claimed_from) VALUES "
                "(?, 'task', ?, ?, ?)",
                (node_id, node_id, status, "READY" if status == "IMPLEMENTING" else None),
            )
        conn.executemany(
            "INSERT INTO node_verifications (node_id, verification_type, target_path, "
            "expected_pattern) VALUES (?, 'test_command', ?, ?)",
            [("T", "unit", WRAPPED), ("T", "plain", PLAIN), ("H", "timeout 30 make lint", None)],
        )
        conn.execute(f"INSERT INTO leases VALUES ({', '.join('?' for _ in LEASE)})", LEASE)
        conn.execute("PRAGMA user_version = 11")
        conn.commit()
    finally:
        conn.close()
    (root / ".taskmanager" / "config.yaml").write_text(yaml.safe_dump(CONFIG))
    return state_db


def test_migrate_strips_rows_and_gate_commands_clamps_limits_and_sets_the_wrapper(
    tmp_path: Path,
) -> None:
    state_db = schema_11_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"

    said = tm("db", "migrate", "-C", str(tmp_path)).splitlines()

    assert rows(state_db, COMMANDS) == [
        ("T", "unit", STRIPPED),
        ("T", "plain", PLAIN),
        ("H", "make lint", None),
    ]
    assert yaml.safe_load(config.read_text()) == MIGRATED_CONFIG
    assert ConfigStore(tmp_path).project().run_wrapper == WRAPPER
    assert rows(state_db, "SELECT * FROM leases") == [(*LEASE, None, LEASE[6])]
    assert migrated_through_every_step(state_db)
    backup = DatabaseManager(tmp_path / ".taskmanager").state_backup(11)
    assert rows(backup, COMMANDS)[0] == ("T", "unit", WRAPPED)
    changed = [
        f"T test_command unit: removed `timeout 240`, `{WRAPPER}`",
        "H test_command timeout 30 make lint: removed `timeout 30`",
        "repos.core.gates.main.command: removed `systemd-run --user --scope`",
        "repos.core.gates.main.timeout: 3600 -> 600",
        "verify_timeout: 1200 -> 600",
        "verify_budget: set to 600",
        f"run_wrapper: set to `{WRAPPER}`",
    ]
    assert [line for line in said if line in changed] == changed

    stored = (rows(state_db, COMMANDS), config.read_text())
    again = tm("db", "migrate", "-C", str(tmp_path))
    assert "nothing to migrate" in again
    assert (rows(state_db, COMMANDS), config.read_text()) == stored
    rerun = rewrite_stored([("T", STRIPPED), ("H", "make lint")], MIGRATED_CONFIG)
    assert (rerun.rows, rerun.document, rerun.lines) == ([None, None], None, [])


def test_a_config_the_rewrite_would_leave_invalid_refuses_the_migration_with_nothing_changed(
    tmp_path: Path,
) -> None:
    state_db = schema_11_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(
        yaml.safe_dump({"repos": {"core": {"gates": {"main": {"command": "timeout 60 "}}}}})
    )
    before = (rows(state_db, COMMANDS), config.read_text())

    done = runner.invoke(app, ["db", "migrate", "-C", str(tmp_path)])

    assert done.exit_code == 1
    assert "repos.core.gates.main.command" in done.output
    assert rows(state_db, "PRAGMA user_version") == [(11,)]
    assert (rows(state_db, COMMANDS), config.read_text()) == before


def test_a_wrapper_taken_out_where_no_config_file_exists_is_kept_in_a_new_one(
    tmp_path: Path,
) -> None:
    schema_11_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.unlink()

    said = tm("db", "migrate", "-C", str(tmp_path)).splitlines()

    assert yaml.safe_load(config.read_text()) == {"run_wrapper": WRAPPER, "verify_timeout": 240}
    assert f"run_wrapper: set to `{WRAPPER}`" in said


def test_the_largest_stripped_timeout_raises_verify_timeout(tmp_path: Path) -> None:
    state_db = schema_11_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(yaml.safe_dump({"run_wrapper": WRAPPER}))
    with sqlite3.connect(state_db) as conn:
        conn.executemany(
            "INSERT INTO node_verifications (node_id, verification_type, target_path, "
            "expected_pattern) VALUES ('T', 'test_command', ?, ?)",
            [("long", "timeout 500 make long"), ("longer", "timeout 15m make longer")],
        )
    conn.close()

    said = tm("db", "migrate", "-C", str(tmp_path)).splitlines()

    assert yaml.safe_load(config.read_text()) == {
        "run_wrapper": WRAPPER,
        "verify_timeout": 600,
        "verify_budget": 600,
    }
    assert "verify_timeout: set to 600, the largest timeout taken out of a row" in said
    assert "verify_budget: set to 600" in said
    assert [line for line in said if "is above verify_timeout" in line] == [
        "T test_command longer: its timeout of 900 s is above verify_timeout 600"
    ]


def test_each_migration_run_holds_only_the_row_timeouts_it_took_out(tmp_path: Path) -> None:
    schema_11_estate(tmp_path)
    db = DatabaseManager(tmp_path / ".taskmanager")

    config = ConfigStore(tmp_path)
    # The named steps read the config, so the stored one is migrated first, as `tm db migrate` does.
    first = (
        db.migrate_state(
            before_commit=lambda _: config.migrate_stored(db.wrappers, db.row_timeouts)
        ),
        db.row_timeouts,
    )
    second = (db.migrate_state(), db.row_timeouts)
    db.close()

    assert first == (
        11,
        [("T test_command unit", 240), ("H test_command make lint", 30)],
    )
    assert second == (None, [])


def test_a_step_after_the_strip_that_fails_leaves_config_yaml_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db = schema_11_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    before = (rows(state_db, COMMANDS), config.read_text())

    def failing(conn: sqlite3.Connection) -> None:
        raise RuntimeError("the next schema failed")

    monkeypatch.setitem(STATE_MIGRATIONS, 13, failing)
    done = runner.invoke(app, ["db", "migrate", "-C", str(tmp_path)])

    assert isinstance(done.exception, RuntimeError)
    assert rows(state_db, "PRAGMA user_version") == [(11,)]
    assert (rows(state_db, COMMANDS), config.read_text()) == before


def test_the_migration_writes_config_yaml_holding_the_config_stores_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema_11_estate(tmp_path)
    held: list[bool] = []

    def write(path: Path, document: dict[str, object]) -> None:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.append(True)
        else:
            held.append(False)
        finally:
            os.close(fd)
        strip.write_document(path, document)

    monkeypatch.setattr(config_module, "write_document", write)
    tm("db", "migrate", "-C", str(tmp_path))

    assert held == [True]
    assert yaml.safe_load((tmp_path / ".taskmanager" / "config.yaml").read_text()) == (
        MIGRATED_CONFIG
    )


def test_the_cap_the_migration_clamps_to_bounds_the_config_model(estate: Path) -> None:
    for key in ("verify_timeout", "repos.core.gates.main.timeout"):
        done = runner.invoke(app, ["config", "set", key, str(LIMIT_CAP + 1), "-C", str(estate)])
        assert done.exit_code == 1, done.output
        assert f"less than or equal to {LIMIT_CAP}" in done.output
    tm("config", "set", "verify_budget", str(LIMIT_CAP), "-C", str(estate))
    tm("config", "set", "verify_timeout", str(LIMIT_CAP), "-C", str(estate))

    assert ConfigStore(estate).project().repos["core"].gates["main"].timeout == LIMIT_CAP


def wrapped_row(nodes: NodeRepository, node_id: str) -> None:
    nodes.add_verification(
        NodeVerification(
            node_id=node_id,
            verification_type=VerificationType.TEST_COMMAND,
            target_path="unit",
            expected_pattern=WRAPPED,
        )
    )


@pytest.fixture(scope="module")
def archived_template(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An estate whose archive.db holds spec S, its task S-T and S-T's wrapped row."""
    root = tmp_path_factory.mktemp("archived") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    nodes = NodeRepository(DatabaseManager(root / ".taskmanager"))
    for node_id, kind in (("S", NodeKind.SPEC), ("S-T", NodeKind.TASK)):
        nodes.save_node(Node(id=node_id, kind=kind, title=node_id, status=Status.COMPLETED))
    nodes.add_relation(
        NodeRelation(source_id="S", target_id="S-T", relation_type=RelationType.CONTAINS)
    )
    wrapped_row(nodes, "S-T")
    archive_spec(root, "S")
    nodes.db.close()
    return root


@pytest.fixture
def archived(archived_template: Path, tmp_path: Path) -> Path:
    root = tmp_path / "estate"
    shutil.copytree(archived_template, root, symlinks=True)
    return root


def test_an_archived_row_is_stripped_by_the_archive_pass_and_comes_back_stripped(
    archived: Path,
) -> None:
    conn = sqlite3.connect(archive_path(archived))
    # Without the columns later schemas add, as a schema-11 archive is.
    conn.execute("ALTER TABLE nodes DROP COLUMN fix_disputed")
    conn.execute("ALTER TABLE node_relations DROP COLUMN stage")
    conn.execute("ALTER TABLE external_relations DROP COLUMN stage")
    pre_registry(conn, 11)
    before_schema_21(conn)
    before_schema_20(conn)
    before_schema_19(conn)
    before_schema_18(conn)
    conn.execute("ALTER TABLE node_findings DROP COLUMN tip")
    conn.commit()
    conn.close()
    config = ConfigStore(archived).document()

    said = tm("db", "migrate", "-C", str(archived)).splitlines()
    tm("spec", "unarchive", "S", "-C", str(archived))

    assert f"archive.db S-T test_command unit: removed `timeout 240`, `{WRAPPER}`" in said
    assert f"run_wrapper: set to `{WRAPPER}`" in said
    assert rows(archived / ".taskmanager" / "state.db", COMMANDS) == [("S-T", "unit", STRIPPED)]
    assert ConfigStore(archived).document() == {**(config or {}), "run_wrapper": WRAPPER}


def test_restore_rewrites_an_exports_rows_and_config_as_the_migration_does(
    archived: Path, tmp_path: Path
) -> None:
    nodes = NodeRepository(closed_with_test(DatabaseManager(archived / ".taskmanager")))
    nodes.save_node(Node(id="T", kind=NodeKind.TASK, title="T"))
    wrapped_row(nodes, "T")
    export = tmp_path / "export"
    tm("export", str(export), "-C", str(archived))
    (export / "_config.json").write_text(json.dumps(CONFIG))
    restored = tmp_path / "restored"
    expected = rewrite_stored([("T test_command unit", WRAPPED)], CONFIG)

    said = tm("restore", str(export), "-C", str(restored))

    assert expected.rows == [STRIPPED]
    assert expected.document == MIGRATED_CONFIG
    assert rows(restored / ".taskmanager" / "state.db", COMMANDS) == [("T", "unit", STRIPPED)]
    assert rows(archive_path(restored), COMMANDS) == [("S-T", "unit", STRIPPED)]
    assert ConfigStore(restored).document() == MIGRATED_CONFIG
    assert [line for line in said.splitlines() if line in expected.lines] == expected.lines


def test_restore_of_an_export_with_no_config_keeps_its_archives_wrapper_in_the_estates_config(
    archived: Path, tmp_path: Path
) -> None:
    nodes = NodeRepository(closed_with_test(DatabaseManager(archived / ".taskmanager")))
    nodes.save_node(Node(id="T", kind=NodeKind.TASK, title="T"))
    nodes.add_verification(
        NodeVerification(
            node_id="T",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="unit",
            expected_pattern=STRIPPED,
        )
    )
    export = tmp_path / "export"
    tm("export", str(export), "-C", str(archived))
    (export / "_config.json").unlink()
    restored = tmp_path / "restored"

    said = tm("restore", str(export), "-C", str(restored)).splitlines()

    assert rows(restored / ".taskmanager" / "state.db", COMMANDS) == [("T", "unit", STRIPPED)]
    assert rows(archive_path(restored), COMMANDS) == [("S-T", "unit", STRIPPED)]
    assert ConfigStore(restored).document() == {"run_wrapper": WRAPPER}
    assert f"run_wrapper: set to `{WRAPPER}`" in said


def timed_row(nodes: NodeRepository, command: str) -> None:
    nodes.save_node(Node(id="T", kind=NodeKind.TASK, title="T"))
    nodes.add_verification(
        NodeVerification(
            node_id="T",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="unit",
            expected_pattern=command,
        )
    )


def test_restore_of_an_export_without_config_sets_the_limit_from_its_rows(
    archived: Path, tmp_path: Path
) -> None:
    timed_row(
        NodeRepository(closed_with_test(DatabaseManager(archived / ".taskmanager"))),
        f"timeout 90 {PLAIN}",
    )
    export = tmp_path / "export"
    tm("export", str(export), "-C", str(archived))
    (export / "_config.json").unlink()
    restored = tmp_path / "restored"

    said = tm("restore", str(export), "-C", str(restored)).splitlines()

    assert rows(restored / ".taskmanager" / "state.db", COMMANDS) == [("T", "unit", PLAIN)]
    assert rows(archive_path(restored), COMMANDS) == [("S-T", "unit", STRIPPED)]
    assert ConfigStore(restored).document() == {"run_wrapper": WRAPPER, "verify_timeout": 90}
    assert "verify_timeout: set to 90, the largest timeout taken out of a row" in said


def test_restore_of_an_export_with_config_names_each_row_above_the_limit_once(
    archived: Path, tmp_path: Path
) -> None:
    timed_row(
        NodeRepository(closed_with_test(DatabaseManager(archived / ".taskmanager"))),
        f"timeout 500 {PLAIN}",
    )
    export = tmp_path / "export"
    tm("export", str(export), "-C", str(archived))
    (export / "_config.json").write_text(json.dumps({"verify_budget": 200}))
    restored = tmp_path / "restored"

    said = tm("restore", str(export), "-C", str(restored)).splitlines()

    assert ConfigStore(restored).document() == {
        "run_wrapper": WRAPPER,
        "verify_budget": 200,
        "verify_timeout": 200,
    }
    assert [line for line in said if "verify_timeout" in line] == [
        "verify_timeout: set to 200, the largest timeout taken out of a row",
        "T test_command unit: its timeout of 500 s is above verify_timeout 200",
    ]


def test_a_row_above_the_limit_is_named_by_the_label_state_db_holds_once_stripped(
    tmp_path: Path,
) -> None:
    state_db = schema_11_estate(tmp_path)
    with sqlite3.connect(state_db) as conn:
        conn.executemany(
            "INSERT INTO node_verifications (node_id, verification_type, target_path, "
            "expected_pattern) VALUES ('H', 'test_command', ?, NULL)",
            [("timeout 900 make slow",), ("timeout 800 make lint",)],
        )
    conn.close()

    said = tm("db", "migrate", "-C", str(tmp_path)).splitlines()

    assert rows(state_db, COMMANDS) == [
        ("T", "unit", STRIPPED),
        ("T", "plain", PLAIN),
        ("H", "make lint", None),
        ("H", "make slow", None),
    ]
    assert [line for line in said if "is above verify_timeout" in line] == [
        "H test_command make slow: its timeout of 900 s is above verify_timeout 600",
        "H test_command make lint: its timeout of 800 s is above verify_timeout 600",
    ]


def test_restore_names_a_row_above_the_limit_by_the_label_it_restores(
    archived: Path, tmp_path: Path
) -> None:
    nodes = NodeRepository(closed_with_test(DatabaseManager(archived / ".taskmanager")))
    nodes.save_node(Node(id="T", kind=NodeKind.TASK, title="T"))
    nodes.add_verification(
        NodeVerification(
            node_id="T",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="timeout 500 make slow",
        )
    )
    export = tmp_path / "export"
    tm("export", str(export), "-C", str(archived))
    (export / "_config.json").write_text(json.dumps({"verify_budget": 200}))
    restored = tmp_path / "restored"

    said = tm("restore", str(export), "-C", str(restored)).splitlines()

    assert rows(restored / ".taskmanager" / "state.db", COMMANDS) == [("T", "make slow", None)]
    assert [line for line in said if "is above verify_timeout" in line] == [
        "T test_command make slow: its timeout of 500 s is above verify_timeout 200"
    ]
