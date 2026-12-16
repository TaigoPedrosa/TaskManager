"""Lock keys against the code, through the real CLI on one estate: `tm task start` and `tm import`
refuse a key that names nothing, and `tm task declare` and `tm task update` add keys mid-step,
refused while a started node of the step's domain holds a conflicting one."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from support.closing import closed_with_test
from support.proofs import prove_estate
from support.published import publish
from typer.testing import CliRunner

from integration.flow_estate import based, copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.di.container import create_container
from taskmanager.engine.claims.start import ClaimsStart
from taskmanager.renderers.importers import BulkImporter

CONF = """import os


class Config:
    slots = 1

    def load(self) -> int:
        return 1


class Store:
    def save(self) -> None:
        return None
"""
CONF_TRIMMED = """import os


class Config:
    slots = 1
"""
GUIDE = """# Guide

## Use

use text

## Note

note text

## Many

first

## Many

second
"""
GUIDE_DUPLICATED = GUIDE.replace("## Many", "## Note", 1).replace("## Many", "## Note", 1)

CONF_KEY = "src/conf.py"
GUIDE_KEY = "docs/guide.md"
SLOTS = f"{CONF_KEY}::Config.slots"

runner = CliRunner()


def _tm(root: Path, *args: str, stdin: str | None = None) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)], input=stdin)


def _ok(root: Path, *args: str, stdin: str | None = None) -> Result:
    done = _tm(root, *args, stdin=stdin)
    assert done.exit_code == 0, done.output
    return done


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _task(task_id: str, declared: list[str], shared: list[str] | None = None) -> dict[str, Any]:
    frontmatter: dict[str, Any] = {"declared_files": declared}
    if shared is not None:
        frontmatter["shared_files"] = shared
    return {"id": task_id, "title": task_id, "target_repo": "core", "frontmatter": frontmatter}


def _document(plan: str, *tasks: dict[str, Any], spec: str | None = None) -> str:
    spec = spec or plan.split("-")[0]
    return json.dumps(
        {
            "spec": {"id": spec, "title": spec},
            "plans": [{"id": plan, "title": plan, "tasks": list(tasks)}],
        }
    )


def _build(root: Path) -> None:
    clone = root / "core"
    publish(clone, {CONF_KEY: CONF, GUIDE_KEY: GUIDE})
    _ok(
        root,
        "import",
        stdin=json.dumps(
            {
                "spec": {"id": "S", "title": "S"},
                "plans": [
                    {
                        "id": "S-P",
                        "title": "S-P",
                        "tasks": [
                            _task("ok", [f"{CONF_KEY}::Config.load"]),
                            _task(
                                "grow",
                                [f"{CONF_KEY}::Config.retries"],
                                [f"{CONF_KEY}::Config"],
                            ),
                            _task("holder", [SLOTS]),
                            _task("declarer", [f"{GUIDE_KEY}#Guide#Use"]),
                            _task("done", [f"{CONF_KEY}::Store.save"]),
                            _task("idle", [f"{GUIDE_KEY}#Guide#Many[1]"]),
                        ],
                    },
                    {
                        "id": "S-Q",
                        "title": "S-Q",
                        "tasks": [
                            _task("gone", [f"{CONF_KEY}::Store.save"]),
                            _task("missing", [f"{CONF_KEY}::Config.load"]),
                            _task("dup", [f"{GUIDE_KEY}#Guide#Note"]),
                            _task("elsewhere", [SLOTS]),
                        ],
                    },
                ],
            }
        ),
    )
    # The plan branch moves on after the import, which read these keys where the claim will.
    _git(clone, "checkout", "-q", "-b", "tm/S-Q")
    publish_branch = {CONF_KEY: CONF_TRIMMED, GUIDE_KEY: GUIDE_DUPLICATED}
    for name, text in publish_branch.items():
        (clone / name).write_text(text)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "plan branch")
    _git(clone, "checkout", "-q", "main")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ClaimsStart, "gate_unproved", lambda self, node, snap: None)
        prove_estate(root)
        for task_id in ("ok", "grow", "holder", "declarer", "done", "elsewhere"):
            start = yaml.safe_load(
                _ok(
                    root, "task", "start", task_id, "--agent", "a", "--session", "s", "--yaml"
                ).stdout
            )
            assert start["action"] == "implement", start
            (root / f"{task_id}.json").write_text(json.dumps(start))
        done = json.loads((root / "done.json").read_text())
        worktree = Path(done["worktree"])
        (worktree / CONF_KEY).write_text(CONF.replace("return None", "return None  # saved"))
        _git(worktree, "add", "-A")
        _git(worktree, "commit", "-q", "-m", "save")
        _ok(root, "verify", "run", "done", "--ref", "tm/done")
        _ok(root, "task", "complete", "done", "--agent", "a", "--token", done["token"])


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return copied("lock-declare", _build, tmp_path_factory.mktemp("declare") / "estate")


def _said(done: Result) -> str:
    return " ".join(done.output.split())


def _token(root: Path, task_id: str) -> list[str]:
    return ["--agent", "a", "--token", json.loads((root / f"{task_id}.json").read_text())["token"]]


def _get(root: Path, task_id: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(_ok(root, "task", "get", task_id, "--json").stdout)
    return found


def _rows(root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = json.loads(_ok(root, "run", "list", "--json").stdout)["locks"]
    return rows


def test_a_claim_passes_over_an_existing_key_and_over_a_new_name_whose_parent_is_shared(
    root: Path,
) -> None:
    held = {(row["task_id"], row["scope"], row["lock_type"]) for row in _rows(root)}

    assert ("ok", "::Config.load", "exclusive") in held
    assert ("grow", "::Config.retries", "exclusive") in held
    assert ("grow", "::Config", "shared") in held


def test_a_claim_on_a_land_on_branch_not_cut_yet_reads_the_default_branch(root: Path) -> None:
    document = json.loads(_document("L-P", _task("landon", [f"{CONF_KEY}::Config.load"]), spec="L"))
    document["spec"]["frontmatter"] = {"merge_on": "release"}
    _ok(root, "import", stdin=json.dumps(document))
    prove_estate(root, "landon")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ClaimsStart, "gate_unproved", lambda self, node, snap: None)
        done = _tm(root, "task", "start", "landon", "--agent", "a", "--session", "s", "--yaml")

    assert done.exit_code == 0, done.output


def test_a_claim_refuses_a_new_name_whose_parent_is_not_declared_shared_and_writes_nothing(
    root: Path,
) -> None:
    done = _tm(root, "task", "start", "missing", "--agent", "a", "--session", "s", "--yaml")

    assert done.exit_code != 0
    assert (
        f"missing: {CONF_KEY}::Config.load is new in {CONF_KEY} and its parent is not declared: "
        f"add {CONF_KEY}::Config to shared_files"
    ) in _said(done)
    assert _get(root, "missing")["status"] == "READY"
    assert "missing" not in {row["task_id"] for row in _rows(root)}


def test_a_claim_refuses_a_key_whose_parent_is_missing_too_naming_its_nearest_ancestor(
    root: Path,
) -> None:
    done = _tm(root, "task", "start", "gone", "--agent", "a", "--session", "s", "--yaml")

    assert done.exit_code != 0
    said = _said(done)
    assert f"gone: {CONF_KEY}::Store.save names nothing in {CONF_KEY}" in said
    assert f"its nearest existing ancestor is {CONF_KEY}; " in said
    assert "tm task update gone --set declared_files=[...]" in said
    assert _get(root, "gone")["status"] == "READY"
    assert "gone" not in {row["task_id"] for row in _rows(root)}


def test_a_claim_refuses_a_duplicate_heading_written_without_its_index_listing_them(
    root: Path,
) -> None:
    done = _tm(root, "task", "start", "dup", "--agent", "a", "--session", "s", "--yaml")

    assert done.exit_code != 0
    assert (
        f"dup: {GUIDE_KEY}#Guide#Note names 3 headings of one text in {GUIDE_KEY}: write one of "
        "Note[1], Note[2], Note[3]"
    ) in _said(done)
    assert "dup" not in {row["task_id"] for row in _rows(root)}


def _dry_run(root: Path, plan: str, *tasks: dict[str, Any]) -> Result:
    return _tm(root, "import", "--dry-run", stdin=_document(plan, *tasks, spec=plan + "S"))


def test_import_passes_an_existing_key_and_a_new_name_under_a_shared_parent(root: Path) -> None:
    done = _dry_run(
        root,
        "A-P",
        _task("A-P-1", [f"{CONF_KEY}::Config.load", f"{GUIDE_KEY}#Guide#Many[2]"]),
        _task("A-P-2", [f"{CONF_KEY}::Config.retries"], [f"{CONF_KEY}::Config"]),
        _task(
            "A-P-3",
            [f"{CONF_KEY}::Config.sub", f"{CONF_KEY}::Config.sub.go"],
            [f"{CONF_KEY}::Config"],
        ),
    )

    assert done.exit_code == 0, done.output
    assert "Would import stdin; nothing written" in done.output


REFUSED_AT_IMPORT = [
    (
        [f"{CONF_KEY}::Config.retries"],
        (
            f"A-P-1: {CONF_KEY}::Config.retries is new in {CONF_KEY} and its parent is not "
            f"declared: add {CONF_KEY}::Config to shared_files"
        ),
    ),
    (
        [f"{CONF_KEY}::Config.retries.deep"],
        (
            f"A-P-1: {CONF_KEY}::Config.retries.deep names nothing in {CONF_KEY}: its nearest "
            f"existing ancestor is {CONF_KEY}::Config; declare the missing scopes with tm task "
            "update A-P-1 --set declared_files=[...]"
        ),
    ),
    (
        [f"{GUIDE_KEY}#Guide#Many"],
        (
            f"A-P-1: {GUIDE_KEY}#Guide#Many names 2 headings of one text in {GUIDE_KEY}: write "
            "one of Many[1], Many[2]"
        ),
    ),
    (
        [f"{GUIDE_KEY}#Guide#Gone#Deeper"],
        (
            f"A-P-1: {GUIDE_KEY}#Guide#Gone#Deeper names nothing in {GUIDE_KEY}: its nearest "
            f"existing ancestor is {GUIDE_KEY}#Guide;"
        ),
    ),
]


def test_import_passes_a_key_a_dependency_adds_and_refuses_it_without_the_dependency(
    root: Path,
) -> None:
    adds = _task("A-P-1", [f"{CONF_KEY}::Config.retries"], [f"{CONF_KEY}::Config"])
    uses = _task("A-P-2", [f"{CONF_KEY}::Config.retries.deep"])
    uses["depends_on"] = ["A-P-1"]

    waiting = _dry_run(root, "A-P", adds, uses)
    alone = _dry_run(root, "A-P", adds, _task("A-P-2", [f"{CONF_KEY}::Config.retries.deep"]))

    assert waiting.exit_code == 0, waiting.output
    assert alone.exit_code != 0
    assert "A-P-2" in _said(alone)


@pytest.mark.parametrize(("declared", "said"), REFUSED_AT_IMPORT)
def test_import_refuses_each_key_the_code_lacks_under_dry_run_and_writes_nothing(
    root: Path, declared: list[str], said: str
) -> None:
    for dry in (True, False):
        flags = ["--dry-run"] if dry else []
        done = _tm(
            root,
            "import",
            *flags,
            stdin=_document("B-P", _task("A-P-1", declared), spec="BS"),
        )

        assert done.exit_code != 0
        assert f"import refused, nothing written: stdin: {said}" in _said(done)
    assert _tm(root, "task", "get", "A-P-1", "--json").exit_code != 0


def test_import_checks_nothing_where_the_target_branch_cannot_be_read(tmp_path: Path) -> None:
    estate = based(tmp_path / "estate")
    _ok(estate, "config", "set", "repos.core.default_branch", "trunk")

    done = _tm(
        estate,
        "import",
        "--dry-run",
        stdin=_document("A-P", _task("A-P-1", [f"{CONF_KEY}::Config.retries"]), spec="AS"),
    )

    assert done.exit_code == 0, done.output


def test_restore_of_started_work_runs_no_git_check(root: Path, tmp_path: Path) -> None:
    export, fresh = tmp_path / "export", based(tmp_path / "fresh")
    _ok(root, "export", str(export))

    _ok(fresh, "restore", str(export))

    assert _get(fresh, "done")["declared_files"] == [f"{CONF_KEY}::Store.save"]


def test_declare_refuses_a_key_the_grammar_does_not_read(root: Path) -> None:
    done = _tm(root, "task", "declare", "declarer", "--add", "/abs/a.py", *_token(root, "declarer"))

    assert done.exit_code != 0
    assert "lock key '/abs/a.py' is refused: the path is absolute" in _said(done)


def test_declare_adds_a_key_exclusive_and_locks_it_in_the_steps_domain(root: Path) -> None:
    key = f"{CONF_KEY}::Config.timeout"

    _ok(root, "task", "declare", "declarer", "--add", key, *_token(root, "declarer"))

    assert key in _get(root, "declarer")["declared_files"]
    assert ("declarer", "::Config.timeout", "exclusive", "S-P") in {
        (r["task_id"], r["scope"], r["lock_type"], r["domain"]) for r in _rows(root)
    }


def test_declare_shared_adds_the_key_shared_and_a_plain_add_upgrades_it_to_exclusive(
    root: Path,
) -> None:
    key = f"{GUIDE_KEY}#Guide#Note"
    token = _token(root, "declarer")

    _ok(root, "task", "declare", "declarer", "--add", key, "--shared", *token)
    shared = _get(root, "declarer")
    assert key in shared["shared_files"] and key not in shared["declared_files"]
    assert ("declarer", "#Guide#Note", "shared") in {
        (r["task_id"], r["scope"], r["lock_type"]) for r in _rows(root)
    }

    _ok(root, "task", "declare", "declarer", "--add", key, *token)
    upgraded = _get(root, "declarer")
    assert key in upgraded["declared_files"] and key not in upgraded["shared_files"]
    assert ("declarer", "#Guide#Note", "exclusive") in {
        (r["task_id"], r["scope"], r["lock_type"]) for r in _rows(root)
    }


def test_declare_shared_refuses_a_key_the_step_already_declares_exclusive(root: Path) -> None:
    done = _tm(
        root,
        "task",
        "declare",
        "declarer",
        "--add",
        f"{GUIDE_KEY}#Guide#Use",
        "--shared",
        *_token(root, "declarer"),
    )

    assert done.exit_code != 0
    assert f"{GUIDE_KEY}#Guide#Use already declared exclusive" in _said(done)


def test_declare_refuses_a_key_a_live_holder_of_the_domain_holds_naming_it(root: Path) -> None:
    before = _get(root, "declarer")["declared_files"]

    done = _tm(root, "task", "declare", "declarer", "--add", SLOTS, *_token(root, "declarer"))

    assert done.exit_code != 0
    assert (
        f"core:{SLOTS} (exclusive) conflicts with holder's core:{SLOTS} (exclusive) in S-P"
    ) in _said(done)
    assert "elsewhere" not in _said(done)
    assert _get(root, "declarer")["declared_files"] == before
    assert not any(
        r["task_id"] == "declarer" and r["scope"] == "::Config.slots" for r in _rows(root)
    )


def test_declare_refuses_a_key_a_started_node_awaiting_its_landing_holds_without_a_lease(
    root: Path,
) -> None:
    key = f"{CONF_KEY}::Store"

    done = _tm(root, "task", "declare", "declarer", "--add", key, *_token(root, "declarer"))

    assert done.exit_code != 0
    assert (
        f"core:{key} (exclusive) conflicts with done's core:{CONF_KEY}::Store.save (exclusive) "
        "in S-P"
    ) in _said(done)
    assert not any(r["task_id"] == "declarer" and r["scope"] == "::Store" for r in _rows(root))


def test_declare_takes_a_key_a_node_that_has_not_started_declares(root: Path) -> None:
    key = f"{GUIDE_KEY}#Guide#Many[1]"

    _ok(root, "task", "declare", "declarer", "--add", key, *_token(root, "declarer"))

    assert key in _get(root, "declarer")["declared_files"]


def test_declare_shared_over_a_started_nodes_exclusive_child_passes(root: Path) -> None:
    key = f"{CONF_KEY}::Store"

    _ok(root, "task", "declare", "declarer", "--add", key, "--shared", *_token(root, "declarer"))

    assert key in _get(root, "declarer")["shared_files"]


def test_update_of_a_key_list_on_a_leased_node_follows_the_same_rule(root: Path) -> None:
    before = _get(root, "grow")

    done = _tm(
        root,
        "task",
        "update",
        "grow",
        "--set",
        f'declared_files=["{CONF_KEY}::Config.retries", "{SLOTS}"]',
    )

    assert done.exit_code != 0
    assert f"conflicts with holder's core:{SLOTS} (exclusive) in S-P" in _said(done)
    assert _get(root, "grow")["declared_files"] == before["declared_files"]

    _ok(
        root,
        "task",
        "update",
        "grow",
        "--set",
        f'shared_files=["{CONF_KEY}::Config", "{GUIDE_KEY}#Guide#Many[2]"]',
    )
    assert ("grow", "#Guide#Many[2]", "shared") in {
        (r["task_id"], r["scope"], r["lock_type"]) for r in _rows(root)
    }


def test_a_reimport_of_started_work_runs_no_git_check(root: Path) -> None:
    document = json.loads(
        _document("S-Q", _task("elsewhere", [f"{CONF_KEY}::Gone.deep"]), spec="S")
    )
    importer = closed_with_test(create_container(root)).get(BulkImporter)

    importer.import_dict(document)

    assert _get(root, "elsewhere")["declared_files"] == [f"{CONF_KEY}::Gone.deep"]
