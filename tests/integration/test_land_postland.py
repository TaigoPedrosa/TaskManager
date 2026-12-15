"""A reviewed plan on a scratch estate, driven end to end through `tm import`, `tm task add` and
`POST /api/tasks`: a child added under it lands on its branch with no review of its own unless it
is sensitive, and a child that would land on main unreviewed is refused with its message. A plan
with a migration under it, landed for real, has the fix of its one review re-reviewed once before
that fix lands. A landed plan with review off is never at LANDED: `tm task reset` and the web reset
refuse to put it there, and `tm task update`, the web update and `tm import` refuse to turn review off
on one that is, until it is reset to COMPLETED, or while its review after landing is in step, so a
release or a sweep of that review returns it to LANDED with its review still next."""

import copy
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.proofs import prove_tasks
from typer.testing import CliRunner
from unit.import_seed import seed_import

from taskmanager.cli.main import app as cli_app
from taskmanager.core.models import Node
from taskmanager.core.status import Action, FindingState, JobState, Merge, Severity, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims.result import ClaimResult
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import Landing
from taskmanager.renderers.importers import BulkImporter
from taskmanager.web.app import create_app

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import (
    Templates,
    attach_landing,
    commit,
    declare,
    git,
    make_estate,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import proved, tok

SPEC = {"id": "S", "title": "Spec"}
REVIEWED_PLAN = {
    "spec": SPEC,
    "plans": [{"id": "S-P", "title": "Plan", "review": True, "fix": True}],
}
MIGRATION = "api/migrations/versions/0002_keys.py"
UNREVIEWED_ON_MAIN = (
    "S-P-c: lands on its target main with review off, so its code would land there "
    "unreviewed: S-P's review reads only what lands on its branch; set merge=parent, or run "
    "`tm task update S-P-c --review` on the task, or `tm task update S-P --no-review` on S-P"
)

Create = Callable[[Path, dict[str, Any]], tuple[int, str]]

pytestmark = pytest.mark.usefixtures("unsynced")


def tm(root: Path, *args: str, stdin: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(cli_app, [*args, "-C", str(root)], input=stdin)
    # Rich wraps a long refusal at the terminal width.
    return result.exit_code, " ".join(result.output.split())


def by_import(root: Path, fields: dict[str, Any]) -> tuple[int, str]:
    plan = {"id": "S-P", "title": "Plan", "tasks": [{"id": "S-P-c", "title": "c", **fields}]}
    return tm(root, "import", stdin=json.dumps({"spec": SPEC, "plans": [plan]}))


def by_task_add(root: Path, fields: dict[str, Any]) -> tuple[int, str]:
    args: list[str] = []
    for key, value in fields.items():
        if key == "frontmatter":
            args += [arg for k, v in value.items() for arg in ("--set", f"{k}={json.dumps(v)}")]
        elif key == "merge":
            args += ["--merge", value]
        else:
            args.append(f"--{key}" if value else f"--no-{key}")
    return tm(root, "task", "add", "c", "--plan", "S-P", "--slug", "c", *args)


def by_api(root: Path, fields: dict[str, Any]) -> tuple[int, str]:
    with TestClient(create_app(root)) as client:
        response = client.post(
            "/api/tasks", json={"title": "c", "plan": "S-P", "slug": "c", **fields}
        )
    return response.status_code, response.json().get("detail", "")


def child(root: Path) -> Node | None:
    with DatabaseManager(root / ".taskmanager") as db:
        return NodeRepository(db).get_node("S-P-c")


@pytest.fixture
def root(estate: Path) -> Path:
    code, output = tm(estate, "import", stdin=json.dumps(REVIEWED_PLAN))
    assert code == 0, output
    return estate


@pytest.mark.parametrize(
    ("create", "fields", "flags"),
    [
        (by_task_add, {}, (False, False, Merge.PARENT)),
        (by_api, {}, (False, False, Merge.PARENT)),
        (by_task_add, {"frontmatter": {"sensitive": "migration"}}, (True, True, Merge.PARENT)),
        (by_task_add, {"frontmatter": {"declared_files": [MIGRATION]}}, (True, True, Merge.PARENT)),
    ],
    ids=["plain", "plain-by-api", "sensitive-key", "writes-a-migration"],
)
def test_a_child_added_under_a_reviewed_plan_takes_its_own_review_only_when_sensitive(
    root: Path, create: Create, fields: dict[str, Any], flags: tuple[bool, bool, Merge]
) -> None:
    code, output = create(root, fields)
    assert code in (0, 201), output
    node = child(root)
    assert node is not None and (node.review, node.fix, node.merge) == flags


@pytest.mark.parametrize(
    ("create", "refused", "fields"),
    [
        (by_import, 1, {"merge": "spec"}),
        (by_task_add, 1, {"merge": "spec"}),
        (by_api, 400, {"merge": "spec"}),
        (by_task_add, 1, {"merge": "spec", "review": False, "fix": False}),
    ],
    ids=["by-import", "by-task-add", "by-api", "review-stated-off"],
)
def test_a_child_landing_on_main_unreviewed_under_a_reviewed_plan_is_refused_and_not_written(
    root: Path, create: Create, refused: int, fields: dict[str, Any]
) -> None:
    code, output = create(root, fields)
    assert code == refused, output
    assert UNREVIEWED_ON_MAIN in output
    assert child(root) is None


MAIN_GATE = ProjectConfig(
    repos={
        "api": RepoConfig(
            push=True,
            gates={
                "main": Gate(
                    failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60
                )
            },
        )
    }
)
MIGRATION_PLAN: dict[str, Any] = {
    "spec": SPEC,
    "plans": [
        {
            "id": "S-P",
            "title": "Plan",
            "review": True,
            "fix": True,
            "tasks": [
                {
                    "id": "S-P-M",
                    "title": "M",
                    "target_repo": "api",
                    "frontmatter": {"declared_files": [MIGRATION]},
                }
            ],
        }
    ],
}


def start(claims: Claims, node_id: str, action: Action) -> ClaimResult:
    result = claims.start(node_id, "agent", "s1")
    assert result.action == action, result
    return result


def review(claims: Claims, node_id: str, *blocking: str) -> Status:
    """`node_id`'s review, rejected over each of `blocking`, or approved clean with none."""
    start(claims, node_id, Action.REVIEW)
    for breaks in blocking:
        claims.add_finding(
            node_id, Severity.BLOCKING, MIGRATION, breaks, token=tok(claims, node_id)
        )
    return claims.review(
        node_id, approve=not blocking, clean=not blocking, token=tok(claims, node_id)
    )


def land(claims: Claims, landing: Landing, node_id: str) -> Status:
    result = start(claims, node_id, Action.MERGE)
    assert result.job is not None
    assert landing.run(result.job) == JobState.SUCCEEDED
    return Status(stored(claims, node_id).status)


def build_migration_landed(root: Path) -> Claims:
    """S-P-M, which writes a migration, landed on `tm/S-P`, S-P landed on main with its review owed."""
    claims = make_estate(root, config=MAIN_GATE)
    BulkImporter(claims.nodes, claims.ops).import_dict(copy.deepcopy(MIGRATION_PLAN))
    prove_tasks(claims.nodes)
    landing = attach_landing(claims)
    built = start(claims, "S-P-M", Action.IMPLEMENT)
    assert built.worktree is not None
    commit(Path(built.worktree), MIGRATION, "create table keys();\n", "S-P-M: keys")
    proved(claims, "S-P-M")
    assert claims.complete("S-P-M", token=tok(claims, "S-P-M")) == Status.IMPLEMENTED
    assert review(claims, "S-P-M") == Status.REVIEWED
    assert land(claims, landing, "S-P-M") == Status.COMPLETED
    assert land(claims, landing, "S-P") == Status.LANDED
    return claims


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> Templates:
    return Templates(tmp_path_factory.mktemp("templates"))


@pytest.fixture
def migration_landed(templates: Templates, tmp_path: Path) -> tuple[Claims, Landing]:
    claims = templates.copy("migration", build_migration_landed, tmp_path / "copy")
    return claims, attach_landing(claims)


def test_a_landed_plan_with_a_migration_under_it_has_its_fix_re_reviewed_once_before_it_lands(
    migration_landed: tuple[Claims, Landing],
) -> None:
    claims, landing = migration_landed
    assert review(claims, "S-P", "keys has no primary key") == Status.REVIEWED
    fix = start(claims, "S-P", Action.FIX)
    keyed = "create table keys(id int primary key);\n"
    fixed = commit(Path(fix.worktrees["api"]), MIGRATION, keyed, "fix")
    claims.answer_finding("S-P", 1, FindingState.CLOSED, fixed, token=tok(claims, "S-P"))
    proved(claims, "S-P")
    assert claims.complete("S-P", token=tok(claims, "S-P")) == Status.FIXED

    assert claims.next_step(stored(claims, "S-P"), claims.snapshots.build())[0] == Action.REVIEW
    rereview = start(claims, "S-P", Action.REVIEW)
    assert (rereview.branch, stored(claims, "S-P").status) == ("tm/S-P", Status.REVIEWING)
    assert (
        claims.review("S-P", approve=True, clean=True, token=tok(claims, "S-P")) == Status.REVIEWED
    )
    assert land(claims, landing, "S-P") == Status.COMPLETED


REVIEW_OFF_AT_LANDED = (
    "this node has review off: nothing reviews it at LANDED; reset it to COMPLETED, or turn "
    "review on first"
)
UNREVIEWED = {"review": False, "fix": False}


def build_landed_plan(root: Path, reviewed: bool, child_merge: str) -> Claims:
    """S-P with one unreviewed child landed on its branch, then S-P landed on main."""
    claims = make_estate(root, config=MAIN_GATE)
    plain = {"id": "S-P-A", "title": "A", "target_repo": "api", "merge": "parent", **UNREVIEWED}
    plan = {"id": "S-P", "title": "Plan", "review": reviewed, "fix": reviewed, "tasks": [plain]}
    BulkImporter(claims.nodes, claims.ops).import_dict({"spec": SPEC, "plans": [plan]})
    prove_tasks(claims.nodes)
    # A child stored with `merge: spec` is one a release before squashing created.
    child = stored(claims, "S-P-A")
    claims.nodes.save_node(child.model_copy(update={"merge": Merge(child_merge)}))
    landing = attach_landing(claims)
    built = start(claims, "S-P-A", Action.IMPLEMENT)
    assert built.worktree is not None
    commit(Path(built.worktree), "a.py", "a\n", "S-P-A: a.py")
    declare(claims, "S-P-A", "a.py")
    proved(claims, "S-P-A")
    assert claims.complete("S-P-A", token=tok(claims, "S-P-A")) == Status.IMPLEMENTED
    assert land(claims, landing, "S-P-A") == Status.COMPLETED
    if child_merge == "parent":
        assert land(claims, landing, "S-P") == (Status.LANDED if reviewed else Status.COMPLETED)
    else:
        assert stored(claims, "S-P").status == Status.COMPLETED
    return claims


def landed_plan(
    templates: Templates, tmp_path: Path, *, reviewed: bool, child_merge: str = "parent"
) -> tuple[Claims, Path]:
    claims = templates.copy(
        ("landed", reviewed, child_merge),
        lambda root: build_landed_plan(root, reviewed, child_merge),
        tmp_path / "copy",
    )
    return claims, claims.root


def test_a_landed_plan_with_review_off_refuses_a_reset_to_landed_on_the_cli_and_the_web(
    templates: Templates, tmp_path: Path
) -> None:
    claims, estate = landed_plan(templates, tmp_path, reviewed=False)

    code, output = tm(estate, "task", "reset", "S-P", "--to", "LANDED", "--note", "repair")
    with TestClient(create_app(estate)) as client:
        response = client.post("/api/nodes/S-P/reset", json={"note": "repair", "to": "LANDED"})

    assert (code, REVIEW_OFF_AT_LANDED in output) == (1, True), output
    assert (response.status_code, response.json()["detail"]) == (400, REVIEW_OFF_AT_LANDED)
    assert stored(claims, "S-P").status == Status.COMPLETED


def by_update(estate: Path) -> tuple[int, str]:
    return tm(estate, "task", "update", "S-P", "--no-review", "--no-fix")


def by_patch(estate: Path) -> tuple[int, str]:
    with TestClient(create_app(estate)) as client:
        response = client.patch("/api/nodes/S-P", json=UNREVIEWED)
    return response.status_code, response.json().get("detail", "")


def by_reimport(estate: Path) -> tuple[int, str]:
    plan = {"id": "S-P", "title": "Plan", **UNREVIEWED}
    try:
        seed_import(estate, {"spec": SPEC, "plans": [plan]})
    except ValueError as exc:
        return 1, " ".join(str(exc).split())
    return 0, ""


REVIEW_TURNED_OFF_AT_LANDED = (
    "S-P: review is off at LANDED, so nothing reviews or completes it; reset it to COMPLETED "
    "first, or turn review on"
)


@pytest.mark.parametrize(
    ("turn_off", "refused", "accepted"),
    [(by_update, 1, 0), (by_patch, 400, 200), (by_reimport, 1, 0)],
)
def test_turning_review_off_on_a_landed_plan_is_refused_until_it_is_reset_to_completed(
    templates: Templates,
    tmp_path: Path,
    turn_off: Callable[[Path], tuple[int, str]],
    refused: int,
    accepted: int,
) -> None:
    claims, estate = landed_plan(templates, tmp_path, reviewed=True)

    code, output = turn_off(estate)

    assert (code, REVIEW_TURNED_OFF_AT_LANDED in output) == (refused, True), output
    landed = stored(claims, "S-P")
    assert (landed.status, landed.review, landed.fix) == (Status.LANDED, True, True)
    assert claims.next_step(landed, claims.snapshots.build())[0] == Action.REVIEW
    code, output = tm(estate, "task", "reset", "S-P", "--to", "COMPLETED", "--note", "no review")
    assert code == 0, output
    code, output = turn_off(estate)
    assert code == accepted, output
    completed = stored(claims, "S-P")
    assert (completed.status, completed.review, completed.fix) == (Status.COMPLETED, False, False)


REVIEW_TURNED_OFF_IN_ITS_REVIEW = (
    "S-P: review is off while its review after landing is in step, and a release or a sweep "
    "returns it to LANDED, where nothing reviews or completes it; let that review end, or release "
    "it and reset it to COMPLETED first"
)


@pytest.mark.parametrize(
    ("turn_off", "refused"), [(by_update, 1), (by_patch, 400), (by_reimport, 1)]
)
@pytest.mark.parametrize("swept", [False, True], ids=["released", "swept"])
def test_turning_review_off_during_a_landed_plans_review_is_refused_so_its_end_returns_it_to_review(
    templates: Templates,
    tmp_path: Path,
    turn_off: Callable[[Path], tuple[int, str]],
    refused: int,
    swept: bool,
) -> None:
    claims, estate = landed_plan(templates, tmp_path, reviewed=True)
    start(claims, "S-P", Action.REVIEW)
    if swept:
        # A lapsed lease leaves the node in its step with nothing holding it, as a sweep finds it.
        claims.runtime.release_lease("S-P")

    code, output = turn_off(estate)

    assert (code, REVIEW_TURNED_OFF_IN_ITS_REVIEW in output) == (refused, True), output
    if swept:
        assert claims.sweep() == ["S-P"]
    else:
        claims.release("S-P", token=tok(claims, "S-P"))
    back = stored(claims, "S-P")
    assert (back.status, back.review, back.fix) == (Status.LANDED, True, True)
    assert claims.next_step(back, claims.snapshots.build())[0] == Action.REVIEW


def test_a_landed_container_names_its_backup_branch(templates: Templates, tmp_path: Path) -> None:
    claims, estate = landed_plan(templates, tmp_path, reviewed=True)

    code, output = tm(estate, "task", "get", "S-P", "--json")
    with TestClient(create_app(estate)) as client:
        body = client.get("/api/nodes/S-P").json()
    child_code, child_output = tm(estate, "task", "get", "S-P-A", "--json")

    assert code == 0 and child_code == 0, (output, child_output)
    assert json.loads(output)["backup"] == "tm/S-P"
    assert "backup" not in body["node"]
    assert json.loads(child_output)["backup"] is None
    assert "backup: tm/S-P" in web_merge(body)
    assert stored(claims, "S-P").on_target


def web_merge(body: dict[str, Any]) -> str:
    return {s["key"]: s["content"] for s in body["sections"]}.get("merge", "")


def backup_of(estate: Path, node_id: str) -> tuple[str | None, str, dict[str, Any]]:
    """The `backup` `tm task get --json` prints for `node_id`, the `:merge` section its web body
    sends, and that body's node part."""
    code, output = tm(estate, "task", "get", node_id, "--json")
    assert code == 0, output
    with TestClient(create_app(estate)) as client:
        body = client.get(f"/api/nodes/{node_id}").json()
    return json.loads(output)["backup"], web_merge(body), body["node"]


def test_a_containers_backup_stays_its_own_branch_after_a_fix_continues_it(
    migration_landed: tuple[Claims, Landing],
) -> None:
    claims, _landing = migration_landed
    assert backup_of(claims.root, "S-P")[0] == "tm/S-P"
    assert review(claims, "S-P", "keys has no primary key") == Status.REVIEWED
    api = claims.root / "api"
    old = git(api, "rev-parse", "tm/S-P")

    start(claims, "S-P", Action.FIX)

    backup, merge, node = backup_of(claims.root, "S-P")
    new = git(api, "rev-parse", "tm/S-P")
    assert backup == "tm/S-P"
    assert "backup: tm/S-P" in merge
    assert f"api: tm/S-P continues from {old[:12]}, tm/S merged in at {new[:12]}" in merge
    assert "backup" not in node
    assert not git_branch_exists(api, "tm/S-P@1")


def git_branch_exists(repo: Path, branch: str) -> bool:
    return bool(
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
            capture_output=True,
            check=False,
        ).stdout
    )


def test_a_container_whose_children_landed_on_its_target_names_no_backup(
    templates: Templates, tmp_path: Path
) -> None:
    _, estate = landed_plan(templates, tmp_path, reviewed=False, child_merge="spec")

    backup, merge, _ = backup_of(estate, "S-P")
    assert backup is None
    assert "backup:" not in merge


PARTIAL_CONFIG = ProjectConfig(
    repos={
        repo: RepoConfig(
            push=True,
            gates={
                "main": Gate(
                    failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60
                )
            },
        )
        for repo in ("api", "web")
    }
)
PARTIAL_PLAN = {
    "spec": {"id": "S", "title": "Spec"},
    "plans": [
        {
            "id": "S-P",
            "title": "Plan",
            "review": True,
            "fix": True,
            "tasks": [
                {
                    "id": "S-P-A",
                    "title": "A",
                    "target_repo": "api",
                    "merge": "parent",
                    "review": False,
                    "fix": False,
                    "verifications": [{"type": "file_exists", "target_path": "a.py"}],
                },
                {
                    "id": "S-P-B",
                    "title": "B",
                    "target_repo": "web",
                    "merge": "parent",
                    "review": False,
                    "fix": False,
                },
            ],
        }
    ],
}


def reflog(repo: Path, branch: str) -> list[str]:
    return git(repo, "reflog", "show", branch).splitlines()


@pytest.mark.parametrize("top", [False, True], ids=["on-the-spec-branch", "on-a-top-branch"])
def test_a_fix_claim_keeps_the_branch_of_a_repository_the_red_relanding_never_reached(
    tmp_path: Path, top: bool
) -> None:
    config = PARTIAL_CONFIG.model_copy(deep=True)
    for repo_config in config.repos.values():
        repo_config.push = not top
    claims = make_estate(tmp_path, repos=("api", "web"), config=config)
    document = copy.deepcopy(PARTIAL_PLAN)
    target = "tm/S"
    if top:
        target = "release/x"
        document["spec"]["frontmatter"] = {"land_on": target}
        document["plans"][0]["merge"] = "spec"
    BulkImporter(claims.nodes, claims.ops).import_dict(document)
    prove_tasks(claims.nodes)
    landing = attach_landing(claims)
    for task, path in (("S-P-A", "a.py"), ("S-P-B", "b.py")):
        built = start(claims, task, Action.IMPLEMENT)
        commit(Path(built.worktree), path, "one\n", f"{task}: {path}")
        declare(claims, task, path)
        proved(claims, task)
        assert claims.complete(task, token=tok(claims, task)) == Status.IMPLEMENTED
        assert land(claims, landing, task) == Status.COMPLETED
    assert land(claims, landing, "S-P") == Status.LANDED
    assert stored(claims, "S-P").on_target
    assert review(claims, "S-P", "a.py is stale") == Status.REVIEWED

    fix = start(claims, "S-P", Action.FIX)
    commit(Path(fix.worktrees["api"]), "a.py", None, "fix: api drops a.py")
    web_fix = commit(Path(fix.worktrees["web"]), "b.py", "two\n", "fix: web edits b.py")
    claims.answer_finding("S-P", 1, FindingState.CLOSED, web_fix, token=tok(claims, "S-P"))
    proved(claims, "S-P")
    assert claims.complete("S-P", token=tok(claims, "S-P")) == Status.FIXED

    relanding = start(claims, "S-P", Action.MERGE)
    assert relanding.job is not None
    web = claims.root / "web"
    targets = {name: git(claims.root / name, "rev-parse", target) for name in ("api", "web")}
    assert landing.run(relanding.job) == JobState.OWN_DEFECT
    assert targets == {name: git(claims.root / name, "rev-parse", target) for name in targets}
    assert not git(web, "branch", "--list", "--contains", web_fix, target)
    entries = len(reflog(web, "tm/S-P"))
    retired = git(web, "branch", "--list", "tm/S-P@*")
    retired_api = git(claims.root / "api", "branch", "--list", "tm/S-P@*")
    assert entries > 1

    second = start(claims, "S-P", Action.FIX)

    git(web, "merge-base", "--is-ancestor", web_fix, "tm/S-P")
    assert git(Path(second.worktrees["web"]), "merge-base", "--is-ancestor", web_fix, "HEAD") == ""
    assert git(web, "branch", "--list", "tm/S-P@*") == retired
    assert len(reflog(web, "tm/S-P")) >= entries
    api = claims.root / "api"
    api_cut = Path(second.worktrees["api"])
    # The verify runs on the merge tree before any target moves, so api keeps its fix as well.
    assert git(api, "branch", "--list", "tm/S-P@*") == retired_api
    assert git(api_cut, "ls-files", "a.py") == ""
    assert git(api, "rev-parse", "tm/S-P") == git(api_cut, "rev-parse", "HEAD")
