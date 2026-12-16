import sqlite3
from pathlib import Path

import pytest


def test_the_descriptor_guard_is_registered_for_the_suite(request: pytest.FixtureRequest) -> None:
    assert request.config.pluginmanager.has_plugin("support.descriptors")


def test_a_connection_opened_and_closed_under_tmp_path_passes_under_the_guard(
    tmp_path: Path,
) -> None:
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute("create table t (x)")
    conn.close()
