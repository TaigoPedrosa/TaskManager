import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


def fake_tools(tmp_path: Path) -> tuple[Path, Path]:
    """A `claude` and a `codegraph` that each leave a marker when run."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marks = tmp_path / "marks"
    marks.mkdir()
    for name in ("claude", "codegraph"):
        tool = bin_dir / name
        tool.write_text(f"#!/bin/sh\ntouch {marks / name}\n")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return bin_dir, marks


def test_a_seed_runs_no_claude_or_codegraph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir, marks = fake_tools(tmp_path)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "seed")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "seed@example.com")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    subprocess.run(
        [sys.executable, str(SCRIPT), "empty", "--root", str(tmp_path / "empty")],
        check=True,
        capture_output=True,
    )
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "base"
    root.mkdir()
    module.base(module.Seed(root))

    assert sorted(marks.iterdir()) == []
