from pathlib import Path

from lifecycle_estate import add, attach_landing, section
from support.repos import git
from test_gate_attribution import PATTERN, branch_with, land, open_estate

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import JobState, Merge, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ConfigStore, Gate

GATE = Gate(command="true", failing_pattern=PATTERN, timeout=60)


def hooked(estate: Path, hook: str) -> Claims:
    return open_estate(estate, GATE, after_merge=hook)


def test_after_merge_on_a_container_push_runs_with_its_placeholders_and_a_red_one_is_recorded(
    estate: Path, tmp_path: Path
) -> None:
    log = tmp_path / "hook.log"
    claims = hooked(
        estate,
        f'printf "%s\\n" {{target}} {{branch}} {{node}} {{repo}} "$PWD" > {log}; '
        "echo no forge reachable; exit 3",
    )
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "A", parent="P", merge=Merge.PARENT, status=Status.DONE)
    branch_with(claims.root / "api", "tm/P", {"feature.py": "x = 1\n"})
    landing = attach_landing(claims)
    started = claims.start("P", "merger", "s1")
    assert started.job is not None, started.reason

    assert landing.run(started.job) == JobState.SUCCEEDED

    target, branch, node, repo, cwd = log.read_text().splitlines()
    assert (target, branch, node, repo) == ("main", "tm/P", "P", "api")
    assert Path(cwd).parent == claims.root / claims.config.worktree_dir / "land"
    merge = section(claims, "P", "merge")
    assert "api: after_merge `printf" in merge
    assert "exited 3\nno forge reachable" in merge
    assert "P: P" in git(claims.root / "api", "log", "--format=%s", "origin/main")


def test_after_merge_on_a_task_landing_on_its_spec_s_target_never_runs(
    estate: Path, tmp_path: Path
) -> None:
    log = tmp_path / "hook.log"
    claims = hooked(estate, f"touch {log}")

    _, state = land(claims, "T1", {"feature.py": "x = 1\n"})

    assert state == JobState.SUCCEEDED
    assert not log.exists()
    assert "after_merge" not in section(claims, "T1", "merge")


def test_config_set_after_merge_stores_the_command_under_its_repository(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)

    store.set("repos.api.after_merge", "<your forge's command> {branch} {target}")

    assert store.project().repos["api"].after_merge == "<your forge's command> {branch} {target}"
