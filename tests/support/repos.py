"""A bare origin with a clone and one commit pushed, built once per process and copied."""

import atexit
import shutil
import subprocess
import tempfile
from functools import cache
from pathlib import Path
from typing import NamedTuple

import pytest

from support.durations import shared

IDENTITY = (
    ("user.email", "tm@example.com"),
    ("user.name", "tm"),
    ("commit.gpgsign", "false"),
    ("tag.gpgsign", "false"),
)


class Repo(NamedTuple):
    origin: Path
    clone: Path


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@cache
def template() -> Repo:
    with shared():
        root = Path(tempfile.mkdtemp(prefix="tm-repo-template-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        origin, clone = root / "origin.git", root / "clone"
        git(root, "init", "-q", "--bare", "-b", "main", str(origin))
        git(root, "clone", "-q", str(origin), str(clone))
        git(clone, "symbolic-ref", "HEAD", "refs/heads/main")
        for key, value in IDENTITY:
            git(clone, "config", key, value)
        (clone / "README.md").write_text("readme\n")
        git(clone, "add", "-A")
        git(clone, "commit", "-q", "-m", "init")
        git(clone, "push", "-q", "origin", "HEAD:main")
        git(clone, "fetch", "-q", "origin")
        return Repo(origin, clone)


def copy_repo(origin: Path, clone: Path) -> Path:
    """A copy of the template at these paths, its `origin` URL pointing at the copied origin."""
    source = template()
    origin.parent.mkdir(parents=True, exist_ok=True)
    clone.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source.origin, origin, symlinks=True)
    shutil.copytree(source.clone, clone, symlinks=True)
    git(clone, "remote", "set-url", "origin", str(origin))
    return clone


@pytest.fixture
def origin_repo(tmp_path: Path) -> Repo:
    copy_repo(tmp_path / "origin.git", tmp_path / "clone")
    return Repo(tmp_path / "origin.git", tmp_path / "clone")
