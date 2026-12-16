import os
import shutil
import subprocess
import sys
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


SESSION_CONFTEST = """
import importlib.util

pytest_plugins = ["support.estates", "support.seeds"]

spec = importlib.util.spec_from_file_location("suite_conftest", {suite!r})
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
fresh_estate_template = suite.fresh_estate_template
"""

SESSION_TEMPLATES = """
def test_templates(estate_template, fresh_estate_template):
    assert estate_template.is_dir()
    assert fresh_estate_template.is_dir()
"""


def test_a_session_scoped_estate_template_runs_no_claude_outside_the_tests_tree(
    tmp_path: Path,
) -> None:
    outside = Path(tempfile.mkdtemp())
    marker = outside / "ran"
    try:
        _fake_claude(outside / "bin", marker)
        (tmp_path / "conftest.py").write_text(
            SESSION_CONFTEST.format(suite=str(Path(__file__).resolve().parents[1] / "conftest.py"))
        )
        (tmp_path / "test_templates.py").write_text(SESSION_TEMPLATES)
        tests_dir = Path(__file__).resolve().parents[1]
        env = {
            **os.environ,
            "PATH": f"{outside / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(tests_dir),
        }
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "support.descriptors",
                "-p",
                "no:xdist",
                "-p",
                "no:cacheprovider",
                "-q",
                "--rootdir",
                str(tmp_path),
                "--basetemp",
                str(tmp_path / "base"),
                str(tmp_path / "test_templates.py"),
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert not marker.exists()
    finally:
        shutil.rmtree(outside, ignore_errors=True)
