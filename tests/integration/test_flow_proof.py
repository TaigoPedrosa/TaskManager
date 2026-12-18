"""A task goes from import to a verified landing only through its proof, driven through the real
CLI on a scratch estate: an imported task is held until its row was seen red, the row is red at the
tip until the work is there, and the landing runs it before the target moves."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.closing import closed_with_test
from support.owned import owned_args
from typer.testing import CliRunner, Result

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.engine.merge import MergeJobs

runner = CliRunner()
NODE = "S1-T"
AGENT = ("--agent", "agent-a")
LOG = "landing-ref.log"
# Passes only where the ref holds a.py; its second half records the target the landing ran it on.
ROW = (
    'git -C core cat-file -e "$TM_VERIFY_REF:a.py" && '
    f'git -C core rev-parse "$TM_VERIFY_REF^" >> {LOG}'
)
DOCUMENT = {
    "spec": {"id": "S1", "title": "S", "review": False, "fix": False},
    "tasks": [
        {
            "id": NODE,
            "title": "T",
            "target_repo": "core",
            "merge": "spec",
            "review": False,
            "fix": False,
            "frontmatter": {"declared_files": ["a.py", "b.py"]},
            "verifications": [
                {"type": "test_command", "target_path": "a-landed", "expected_pattern": ROW}
            ],
        }
    ],
}


def tm(root: Path, *args: str, stdin: str | None = None) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)], input=stdin)


def ok(root: Path, *args: str, stdin: str | None = None) -> Result:
    res = tm(root, *args, stdin=stdin)
    assert res.exit_code == 0, (args, res.output)
    return res


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def build(root: Path) -> None:
    ok(root, "import", stdin=json.dumps(DOCUMENT))


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A merge claim spawns its own runner process; the test runs the job in this one.
    monkeypatch.setattr(MergeJobs, "_launch", lambda self, job: None)
    return copied("flow-proof", build, tmp_path / "estate", prove=False)


def start(root: Path) -> tuple[int, dict[str, Any]]:
    res = tm(root, "task", "start", NODE, *AGENT, "--session", "sess-1")
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    return res.exit_code, step


def commit(worktree: Path, name: str) -> None:
    (worktree / name).write_text("x = 1\n")
    git(worktree, "add", name)
    git(worktree, "commit", "-q", "-m", f"add {name}")


def test_a_task_lands_only_after_its_row_was_seen_red_and_passes_at_the_tip(root: Path) -> None:
    code, held = start(root)
    assert (code, held["action"]) == (3, "blocked")
    assert f"unproved: a-landed never seen red (tm verify run {NODE})" in held["reason"]

    seen = tm(root, "verify", "run", NODE, "--ref", "origin/main")
    assert seen.exit_code == 1, seen.output

    code, step = start(root)
    assert (code, step["action"]) == (0, "implement")
    worktree = Path(step["worktree"])
    commit(worktree, "b.py")
    red = closed(root, step["token"])
    assert f"{NODE} #" in red.output and "a-landed" in red.output
    assert "no passing result at the branch tip" in " ".join(red.output.split())

    still = tm(root, "verify", "run", NODE, "--ref", f"tm/{NODE}")
    assert still.exit_code == 1, still.output
    assert closed(root, step["token"]).exit_code == 1

    commit(worktree, "a.py")
    ok(root, "verify", "run", NODE, "--ref", f"tm/{NODE}")
    ok(root, *("task", "complete", NODE), *AGENT, "--token", step["token"])
    parent = git(worktree, "rev-parse", "HEAD^")

    before = git(root / "core", "rev-parse", step["base"])
    landing = start(root)[1]
    assert landing["action"] == "merge"
    lander = MergeJobs.open(root)
    closed_with_test(lander.claims)
    lander.run(landing["job"])
    doc = json.loads(ok(root, "task", "get", NODE, "--json").stdout)
    assert doc["status"] == "DONE"
    # The merge tree equals the tip's, whose pass is cached by tree, so the row is not run again.
    assert (root / LOG).read_text().splitlines()[-1] == parent
    assert git(root / "core", "rev-parse", step["base"]) != before


def closed(root: Path, token: str) -> Result:
    return tm(root, "task", "complete", NODE, *AGENT, "--token", token)
