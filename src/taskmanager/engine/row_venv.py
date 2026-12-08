import contextlib
import io
import os
import shutil
import signal
import subprocess
import tarfile
from pathlib import Path


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, check=False)


def prepare(repo_root: Path, sha: str, into: Path, timeout: int) -> Path | None:
    """A venv for the uv project `sha` holds, built once so each row's `uv run` skips building
    and compiling its own; None when `uv` is missing, the commit is no locked uv project, or the
    sync fails or outlasts `timeout` seconds."""
    if shutil.which("uv") is None:
        return None
    archive = _git(repo_root, "archive", "--format=tar", sha)
    if archive.returncode != 0:
        return None
    tree, venv = into / "tree", into / "venv"
    tree.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(tree, filter="data")
    except tarfile.ReadError:
        return None
    if not (tree / "pyproject.toml").is_file() or not (tree / "uv.lock").is_file():
        return None
    # Its own process group, so a timeout kills what `uv` started and not only `uv`.
    with subprocess.Popen(
        ["uv", "sync", "--frozen", "--quiet"],
        cwd=tree,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv), "UV_COMPILE_BYTECODE": "1"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as proc:
        try:
            proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return None
    return venv if proc.returncode == 0 else None


def row_env(venv: Path) -> dict[str, str]:
    """Makes a row's `uv run` use `venv` as it is, with no sync of its own."""
    return {"UV_PROJECT_ENVIRONMENT": str(venv), "UV_NO_SYNC": "1"}
