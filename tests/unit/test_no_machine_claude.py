import os
import shutil
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app

SCRIPT = '#!/bin/sh\necho x > "{marker}"\necho "[]"\n'


def _fake_claude(directory: Path, marker: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    claude = directory / "claude"
    claude.write_text(SCRIPT.format(marker=marker))
    claude.chmod(0o755)
    return claude


def test_tm_init_runs_no_claude_outside_the_tests_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = Path(tempfile.mkdtemp())
    marker = outside / "ran"
    try:
        _fake_claude(outside / "bin", marker)
        monkeypatch.setenv("PATH", f"{outside / 'bin'}{os.pathsep}{os.environ['PATH']}")
        done = CliRunner().invoke(app, ["init", "-C", str(tmp_path / "estate")])
        assert done.exit_code == 0, done.output
        assert not marker.exists()
    finally:
        shutil.rmtree(outside, ignore_errors=True)


def test_a_claude_the_test_put_under_its_tree_is_found_even_as_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = Path(tempfile.mkdtemp())
    try:
        real = _fake_claude(outside / "bin", outside / "ran")
        file_dir = tmp_path / "file-bin"
        _fake_claude(file_dir, tmp_path / "ran")
        monkeypatch.setenv("PATH", str(file_dir))
        assert shutil.which("claude") == str(file_dir / "claude")

        link_dir = tmp_path / "link-bin"
        link_dir.mkdir()
        (link_dir / "claude").symlink_to(real)
        monkeypatch.setenv("PATH", str(link_dir))
        assert shutil.which("claude") == str(link_dir / "claude")
    finally:
        shutil.rmtree(outside, ignore_errors=True)
