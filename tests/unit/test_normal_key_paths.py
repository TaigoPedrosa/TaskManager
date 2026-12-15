"""State step 0004 writes each stored path once: a path's empty and `.` segments go, its scope
stays, and two verification rows naming one file keep a single row."""

import json
import sqlite3
from importlib import import_module

import pytest

from taskmanager.db.state_steps.baseline import BASELINE_SQL

step = import_module("taskmanager.db.state_steps.0004_normal_key_paths")


@pytest.mark.parametrize(
    ("stored", "plain"),
    [
        ("./a.py", "a.py"),
        ("a//b.py", "a/b.py"),
        ("a/./b.py", "a/b.py"),
        ("./a.py::Config.load", "a.py::Config.load"),
        ("./docs/g.md#Use#Deeper", "docs/g.md#Use#Deeper"),
        ("./src/", "src/"),
        ("a.py", "a.py"),
        ("app/[id]/page.tsx", "app/[id]/page.tsx"),
        (".", "."),
    ],
)
def test_a_path_is_written_without_its_empty_and_dot_segments(stored: str, plain: str) -> None:
    assert step.normal_path(stored) == plain


def test_a_frontmatter_already_plain_is_left_alone() -> None:
    assert step.rewritten({"declared_files": ["a.py"], "shared_files": "x", "other": 1}) is None


def test_a_non_string_item_is_kept_whole() -> None:
    assert step.rewritten({"declared_files": ["./a.py", 3]}) == {"declared_files": ["a.py", 3]}


def test_the_step_rewrites_node_keys_and_file_verifications_and_merges_rows_that_meet() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(BASELINE_SQL)
    conn.execute(
        "INSERT INTO nodes (id, kind, title, status, merge, frontmatter_json) "
        "VALUES ('T', 'task', 'T', 'READY', 'parent', ?)",
        (json.dumps({"declared_files": ["./a.py"], "shared_files": ["./b.py::B"]}),),
    )
    conn.executemany(
        "INSERT INTO node_verifications (node_id, verification_type, target_path) VALUES (?, ?, ?)",
        [
            ("T", "file_exists", "./v.py"),
            ("T", "file_exists", "v.py"),
            ("T", "file_contains", "w//x.py"),
            ("T", "test_command", "./run.sh"),
        ],
    )

    step.apply(conn)

    stored = json.loads(conn.execute("SELECT frontmatter_json FROM nodes").fetchone()[0])
    assert stored == {"declared_files": ["a.py"], "shared_files": ["b.py::B"]}
    assert conn.execute(
        "SELECT verification_type, target_path FROM node_verifications ORDER BY id"
    ).fetchall() == [
        ("file_exists", "v.py"),
        ("file_contains", "w/x.py"),
        ("test_command", "./run.sh"),
    ]
