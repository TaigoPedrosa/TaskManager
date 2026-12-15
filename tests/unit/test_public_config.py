"""Gate config set key by key, and landing and claim failures that name what to do."""

import shutil
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from lifecycle_estate import (
    add,
    attach_landing,
    commit,
    gated,
    git,
    make_estate,
    make_repo,
    proved,
    stored,
)
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.status import Action, JobState, Status
from taskmanager.engine import gates
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ConfigStore, Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import Landing

TRUE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", timeout=60)


def gate(
    command: str, junit: str | None = None, timeout: int | None = None, tests_ran: str | None = None
) -> dict[str, Any]:
    fields = {"command": command, "junit": junit, "tests_ran": tests_ran, "timeout": timeout}
    return {k: v for k, v in fields.items() if v is not None}


WEB = {"web": {"gates": {"main": gate("make web")}}}
WEB_REPOS = {"web": {"gates": {"main": {"command": "make web"}}}}


def tm(root: Path, *args: str) -> tuple[int, str]:
    res = CliRunner().invoke(app, [*args, "-C", str(root)])
    return res.exit_code, res.output


@pytest.fixture
def root(estate: Path) -> Path:
    """An initialised estate whose config holds the `web` repository's main gate alone."""
    ConfigStore(estate).path.write_text(yaml.safe_dump({"repos": WEB_REPOS}), encoding="utf-8")
    return estate


def stored_repos(root: Path) -> dict[str, Any]:
    return dict(yaml.safe_load(ConfigStore(root).path.read_text())["repos"])


@pytest.mark.parametrize(
    ("key", "value", "entry"),
    [
        (
            "repos.app.gates.main.command",
            "true",
            {"gates": {"main": gate("true")}},
        ),
        (
            "repos.app.gates.parent.command",
            "make lint",
            {"gates": {"parent": gate("make lint")}},
        ),
        (
            "repos.app.gates.main",
            "{command: 'cd {worktree} && make', timeout: 60}",
            {"gates": {"main": gate("cd {worktree} && make", None, 60)}},
        ),
        (
            "repos.app.gates",
            "{parent: {command: lint}}",
            {"gates": {"parent": gate("lint")}},
        ),
        ("repos.app.default_branch", "trunk", {"default_branch": "trunk"}),
        ("repos.app", "{default_branch: trunk}", {"default_branch": "trunk"}),
    ],
)
def test_a_dotted_repos_key_merges_into_the_stored_mapping(
    root: Path, key: str, value: str, entry: dict[str, Any]
) -> None:
    code, out = tm(root, "config", "set", key, value)

    assert code == 0, out
    assert stored_repos(root) == {**WEB, "app": entry}


def test_every_gate_field_is_set_on_its_own_and_read_back(root: Path) -> None:
    for gate_name in ("main", "parent"):
        prefix = f"repos.app.gates.{gate_name}"
        for field, value in (
            ("command", "make ci"),
            ("junit", "out/*.xml"),
            ("tests_ran", r"(\d+) passed"),
            ("timeout", "90"),
        ):
            assert tm(root, "config", "set", f"{prefix}.{field}", value)[0] == 0
            assert tm(root, "config", "get", f"{prefix}.{field}") == (0, f"{value}\n")

    full = gate("make ci", "out/*.xml", 90, r"(\d+) passed")
    assert stored_repos(root) == {
        **WEB,
        "app": {"gates": {"main": full, "parent": full}},
    }
    assert ConfigStore(root).project().repos["app"].gates["main"] == Gate(
        command="make ci", junit="out/*.xml", timeout=90, tests_ran=r"(\d+) passed"
    )


def test_the_repository_at_the_tm_root_is_named_dot_in_a_dotted_key(root: Path) -> None:
    assert tm(root, "config", "set", "repos...gates.main.command", "true")[0] == 0

    assert stored_repos(root)["."] == {"gates": {"main": gate("true")}}
    assert tm(root, "config", "get", "repos...gates.main.command") == (0, "true\n")
    assert tm(root, "config", "unset", "repos..")[0] == 0
    assert stored_repos(root) == WEB


def test_a_dotted_key_reads_a_repository_with_no_entry_as_the_defaults(root: Path) -> None:
    assert tm(root, "config", "get", "repos.app.default_branch") == (0, "main\n")
    assert tm(root, "config", "get", "repos.app.gates.main.command") == (0, "\n")


APP = {"app": {"gates": {"main": gate("x")}}}


@pytest.mark.parametrize(
    ("key", "left"),
    [
        ("repos.web.gates.main.junit", {**WEB, **APP}),
        ("repos.web.gates.main", {"web": {"gates": {}}, **APP}),
        ("repos.web.gates", {"web": {}, **APP}),
        (
            "repos.app",
            {"web": {"gates": {"main": gate("make web", "j")}}},
        ),
    ],
)
def test_a_dotted_unset_removes_only_what_it_names(
    root: Path, key: str, left: dict[str, Any]
) -> None:
    assert tm(root, "config", "set", "repos.web.gates.main.junit", "j")[0] == 0
    assert tm(root, "config", "set", "repos.app.gates.main.command", "x")[0] == 0

    code, out = tm(root, "config", "unset", key)

    assert code == 0, out
    assert stored_repos(root) == left


def test_unsetting_the_last_repository_removes_the_repos_key(root: Path) -> None:
    assert tm(root, "config", "set", "lease_ttl", "600")[0] == 0

    assert tm(root, "config", "unset", "repos.web")[0] == 0

    assert yaml.safe_load(ConfigStore(root).path.read_text()) == {"lease_ttl": 600}


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("set", "repos.app.gates.main.junit", "out.xml"), "repos.app.gates.main.command: Field"),
        (("set", "repos.web.gates.main.timeout", "soon"), "repos.web.gates.main.timeout: Input"),
        (("set", "repos.app.default_branch", "a..b"), "repos.app.default_branch: 'a..b'"),
        (("set", "repos.app.gates.main", "{command: ["), "repos.app.gates.main: not valid YAML"),
        (("set", "repos.app.gates.staging.command", "x"), "unknown key 'repos.app.gates.staging"),
    ],
)
def test_a_bad_dotted_write_is_one_line_naming_the_key_and_writes_nothing(
    root: Path, args: tuple[str, ...], message: str
) -> None:
    before = ConfigStore(root).path.read_text()

    code, out = tm(root, "config", *args)

    assert code == 1
    assert message in out and "Traceback" not in out
    assert len(out.strip().splitlines()) == 1
    assert "repos.<repo>[.default_branch|.gates[.<main|parent>" in out
    assert ConfigStore(root).path.read_text() == before


def test_unsetting_the_only_field_of_a_gate_removes_the_gate(root: Path) -> None:
    code, out = tm(root, "config", "unset", "repos.web.gates.main.command")

    assert code == 0, out
    assert stored_repos(root) == {"web": {"gates": {}}}


def test_unsetting_the_command_of_a_gate_that_has_other_fields_is_refused(root: Path) -> None:
    assert tm(root, "config", "set", "repos.web.gates.main.junit", "j")[0] == 0
    before = ConfigStore(root).path.read_text()

    code, out = tm(root, "config", "unset", "repos.web.gates.main.command")

    assert code == 1
    assert "repos.web.gates.main.command: Field" in out
    assert ConfigStore(root).path.read_text() == before


def test_a_whole_repos_value_that_drops_a_repository_is_refused_naming_it(root: Path) -> None:
    before = ConfigStore(root).path.read_text()

    code, out = tm(root, "config", "set", "repos", "{app: {gates: {main: {command: x}}}}")

    assert code == 1
    assert "would drop the settings stored for web" in out
    assert "tm config unset repos.<repo>" in out
    assert ConfigStore(root).path.read_text() == before


def test_a_whole_repos_value_that_keeps_every_repository_is_written(root: Path) -> None:
    code, out = tm(root, "config", "set", "repos", "{web: {}, app: {gates: {main: {command: x}}}}")

    assert code == 0, out
    assert set(stored_repos(root)) == {"web", "app"}
    assert stored_repos(root)["web"] == {}


def test_a_gate_command_keeps_every_brace_that_names_no_placeholder() -> None:
    template = "test -n ${HOME} && awk '{print $1}' f && find . -exec ls {} + && cd {worktree}"

    rendered = gates.render(template, worktree="/w t", node="T1", repo="api", target="main")

    assert rendered == (
        "test -n ${HOME} && awk '{print $1}' f && find . -exec ls {} + && cd '/w t'"
    )


def landing_estate(tmp_path: Path, gate_config: Gate = TRUE) -> tuple[Claims, Landing]:
    repos = {"api": RepoConfig(push=True, gates={"main": gate_config})}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    return claims, attach_landing(claims)


def implemented(claims: Claims, node_id: str = "T1") -> Path:
    """`node_id` claimed, built in the worktree its claim cut, and closed, with review off."""
    path = f"{node_id}.py"
    add(claims, node_id, review=False, files=[path])
    claimed = claims.start(node_id, "builder", "s1")
    assert claimed.action == Action.IMPLEMENT and claimed.worktree is not None
    worktree = Path(claimed.worktree)
    commit(worktree, path, "x = 1\n", "feature")
    proved(claims, node_id)
    claims.complete(node_id, token=claimed.token)
    return worktree


def land(claims: Claims, landing: Landing, node_id: str = "T1") -> tuple[str, JobState]:
    merge = claims.start(node_id, "merger", "s1")
    assert merge.action == Action.MERGE and merge.job is not None, merge.reason
    return merge.job, landing.run(merge.job)


def test_a_gate_command_with_shell_braces_runs_green(tmp_path: Path) -> None:
    template = "test -n \"${HOME}\" && echo a | awk '{print $1}' && test -d {worktree}"
    command = gates.render(template, worktree=str(tmp_path))

    run = gates.run_gate(command, tmp_path, 60, None)

    assert run.exit_code == 0, run.tail


def test_an_unexpected_error_in_a_step_stops_the_job_for_an_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing = landing_estate(tmp_path)
    implemented(claims)

    def boom(*_args: object) -> gates.GateRun:
        raise RuntimeError("the gate runner broke")

    monkeypatch.setattr(gates, "run_gate", boom)

    job_id, state = land(claims, landing)

    job = claims.jobs.get(job_id)
    assert state == JobState.NEEDS_AGENT
    assert job is not None and job.result["reason"] == "error"
    assert job.result["error"] == "RuntimeError: the gate runner broke"


def test_a_landing_with_no_main_gate_names_the_command_that_sets_one(tmp_path: Path) -> None:
    claims, landing = landing_estate(tmp_path)
    implemented(claims)
    merge = claims.start("T1", "merger", "s1")
    assert merge.job is not None, merge.reason
    claims.config.repos["api"] = RepoConfig(push=True)

    job_id, state = merge.job, landing.run(merge.job)

    job = claims.jobs.get(job_id)
    assert state == JobState.NEEDS_AGENT and job is not None
    assert job.result["reason"] == "no gate"
    assert 'tm config set repos.api.gates.main.command "<command>"' in job.result["detail"]
    assert f"tm job resume {job_id}" in job.result["detail"]


@pytest.mark.parametrize(
    ("setup", "branch"),
    [(("remote", "remove", "origin"), "main"), (None, "trunk")],
    ids=["no-origin", "default-branch-not-on-origin"],
)
def test_a_claim_in_a_repository_with_no_origin_branch_is_refused_naming_it(
    tmp_path: Path, setup: tuple[str, ...] | None, branch: str
) -> None:
    repos = {"api": RepoConfig(push=True, default_branch=branch, gates={"main": TRUE})}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    add(claims, "T1")
    api = claims.root / "api"
    if setup is not None:
        git(api, *setup)

    code, out = tm(claims.root, "task", "start", "T1", "--agent", "a", "--session", "s")

    assert code == 1
    assert (
        f"api has no origin/{branch}: tm cuts branches from origin/{branch} and lands by "
        "pushing to origin"
    ) in out
    assert stored(claims, "T1").status == Status.READY
    assert claims.runtime.get_lease("T1") is None
    assert not git(api, "branch", "--list", "tm/T1")


def test_a_lease_records_the_worktree_its_claim_cut(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "T1")

    code, out = tm(claims.root, "task", "start", "T1", "--agent", "a", "--session", "s")
    assert code == 0, out
    worktree = yaml.safe_load(out)["worktree"]

    code, out = tm(claims.root, "run", "list", "--yaml")
    assert code == 0, out
    assert [lease["worktree_path"] for lease in yaml.safe_load(out)["leases"]] == [worktree]
    assert worktree == str(claims.root / ".worktrees" / "api-T1")


def test_a_task_in_the_repository_at_the_tm_root_is_cut_at_its_id(
    tmp_path: Path, estate: Path
) -> None:
    (tmp_path / "solo").mkdir()
    root = make_repo(tmp_path / "solo", "solo")
    shutil.copytree(estate / ".taskmanager", root / ".taskmanager")
    ConfigStore(root).path.unlink()
    with closing(Claims.open(root, ProjectConfig())) as claims:
        add(claims, "SOLO-A", repo=".")
    assert tm(root, "config", "set", "repos...gates.main.command", "true")[0] == 0
    assert tm(root, "config", "set", "repos...gates.main.failing_pattern", r"^(FAIL \S+)$")[0] == 0

    code, out = tm(root, "task", "start", "SOLO-A", "--agent", "a", "--session", "s")

    assert code == 0, out
    assert yaml.safe_load(out)["worktree"] == str(root / ".worktrees" / "SOLO-A")
    assert (root / ".worktrees" / "SOLO-A" / "README.md").exists()


def reset_to_completed(claims: Claims, node_id: str) -> tuple[int, str]:
    git(claims.root / "api", "push", "-q", "origin", f"tm/{node_id}:main")
    return tm(
        claims.root, "task", "reset", node_id, "--to", "COMPLETED", "--note", "landed by hand"
    )


def test_a_completed_landing_removes_its_worktree_unless_it_holds_uncommitted_work(
    tmp_path: Path,
) -> None:
    claims, landing = landing_estate(tmp_path)
    clean = implemented(claims, "T1")
    assert land(claims, landing, "T1")[1] == JobState.SUCCEEDED
    dirty = implemented(claims, "T2")
    (dirty / "notes.txt").write_text("keep me\n")

    assert land(claims, landing, "T2")[1] == JobState.SUCCEEDED

    assert stored(claims, "T1").status == Status.COMPLETED
    assert not clean.exists()
    assert str(clean) not in git(claims.root / "api", "worktree", "list")
    assert git(claims.root / "api", "branch", "--list", "tm/T1")
    assert stored(claims, "T2").status == Status.COMPLETED
    assert (dirty / "notes.txt").read_text() == "keep me\n"


def test_a_reset_to_completed_removes_the_worktree_unless_it_holds_uncommitted_work(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    clean = implemented(claims, "T1")
    assert reset_to_completed(claims, "T1")[0] == 0
    dirty = implemented(claims, "T2")
    (dirty / "notes.txt").write_text("keep me\n")

    code, out = reset_to_completed(claims, "T2")

    assert (code, "Traceback" in out) == (0, False), out
    assert not clean.exists()
    assert stored(claims, "T2").status == Status.COMPLETED
    assert (dirty / "notes.txt").read_text() == "keep me\n"
