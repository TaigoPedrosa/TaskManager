import json
from pathlib import Path
from typing import Any

import pytest
from support.closing import closed_with_test
from support.repos import copy_repo, git
from typer.testing import CliRunner, Result

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Node, NodeRelation
from taskmanager.core.status import Status
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.operations import Operations
from taskmanager.engine.snapshot import roll_up_ancestors

pytest_plugins = ["integration.cli_graph"]

runner = CliRunner()


def tm(root: Path, *args: str, stdin: str | None = None) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)], input=stdin)


def tm_ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def tm_json(root: Path, *args: str) -> Any:
    return json.loads(tm_ok(root, *args, "--json").stdout)


def test_spec_plan_and_task_add_name_what_they_added_and_list_and_get_show_it(
    estate: Path,
) -> None:
    root = str(estate)
    res = runner.invoke(
        app, ["spec", "add", "Auth Spec", "--slug", "AUTH", "--priority", "80", "--path", root]
    )
    assert res.exit_code == 0
    assert "Added spec AUTH" in res.stdout
    res = runner.invoke(
        app,
        ["plan", "add", "User Plan", "--spec", "AUTH", "--slug", "USER", "--path", root],
    )
    assert "Added plan AUTH-USER" in res.stdout
    res = runner.invoke(
        app,
        ["task", "add", "Login", "--plan", "AUTH-USER", "--slug", "LOGIN", "--models", "sonnet"]
        + ["--path", root],
    )
    assert "Added task AUTH-USER-LOGIN" in res.stdout

    assert "Auth Spec" in runner.invoke(app, ["spec", "list", "--path", root]).stdout
    assert (
        "AUTH-USER" in runner.invoke(app, ["plan", "list", "--spec", "AUTH", "--path", root]).stdout
    )
    got = runner.invoke(app, ["task", "get", "AUTH-USER-LOGIN", "--path", root])
    assert "Login" in got.stdout and "sonnet" in got.stdout


def test_plan_add_with_review_and_fix_adds_the_plan(graph: Path) -> None:
    res = tm(graph, "plan", "add", "Review Plan", "--spec", "SPEC", "--slug", "REV", "--review")

    assert res.exit_code == 0, res.output
    assert "Added plan SPEC-REV" in res.stdout


def test_section_set_get_and_render_views_show_the_section(graph: Path) -> None:
    res = tm(
        graph,
        "section",
        "set",
        "SPEC-PLAN-A:steps",
        "--content",
        "- [ ] Implement JWT verification",
    )
    assert "Saved section SPEC-PLAN-A:steps" in res.stdout
    assert "Implement JWT" in tm_ok(graph, "section", "get", "SPEC-PLAN-A:steps").stdout

    summary = tm_ok(graph, "render", "SPEC-PLAN-A", "--view", "summary")
    assert "id: SPEC-PLAN-A" in summary.stdout
    assert "Implement JWT" in tm_ok(graph, "render", "SPEC-PLAN-A", "--view", "subagent").stdout
    full = tm_ok(graph, "render", "SPEC-PLAN-A", "--view", "full")
    assert "id: SPEC-PLAN-A" in full.stdout and "First" in full.stdout


def test_next_lists_a_ready_task_as_a_table_and_as_json(graph: Path) -> None:
    assert "SPEC-PLAN-A" in tm_ok(graph, "next").stdout
    data = tm_json(graph, "next")
    assert any(t["task_id"] == "SPEC-PLAN-A" for t in data)


def test_task_list_and_next_take_a_spec_filter(graph: Path) -> None:
    listed = tm_json(graph, "task", "list", "--spec", "SPEC2")
    assert [t["id"] for t in listed] == ["SPEC2-PLAN3-D"]
    assert "SPEC-PLAN-A" not in tm_ok(graph, "task", "list", "--spec", "SPEC2").stdout
    ready = tm_json(graph, "next", "--spec", "SPEC2")
    assert [t["task_id"] for t in ready] == ["SPEC2-PLAN3-D"]
    assert "spec_id: SPEC2" in tm_ok(graph, "task", "get", "SPEC2-PLAN3-D", "--yaml").stdout
    assert tm_json(graph, "task", "list", "--spec", "none") == []


def test_spec_filter_walks_a_plan_nested_under_another_plan(graph: Path) -> None:
    """A plan nested under another plan is data an older store can hold, so the walk to the spec
    still has to cross it."""
    nodes = closed_with_test(create_container(graph)).get(NodeRepository)
    nodes.save_node(Node(id="SPEC-PLAN-INNER", kind=NodeKind.PLAN, title="Inner"))
    nodes.add_relation(
        NodeRelation(
            source_id="SPEC-PLAN",
            target_id="SPEC-PLAN-INNER",
            relation_type=RelationType.CONTAINS,
        )
    )
    tm_ok(graph, "task", "add", "Nested", "--plan", "SPEC-PLAN-INNER", "--slug", "N")

    assert "spec_id: SPEC" in tm_ok(graph, "task", "get", "SPEC-PLAN-INNER-N", "--yaml").stdout
    ready = tm_json(graph, "next", "--spec", "SPEC")
    assert "SPEC-PLAN-INNER-N" in [t["task_id"] for t in ready]


def test_task_supersede_marks_the_old_task_superseded(graph: Path) -> None:
    res = tm(graph, "task", "supersede", "SPEC-PLAN-A", "SPEC-PLAN2-C")

    assert res.exit_code == 0, res.output
    assert "superseded by" in res.stdout
    assert "SUPERSEDED" in tm_ok(graph, "task", "get", "SPEC-PLAN-A").stdout


def test_task_depends_takes_bare_ids_and_refuses_a_status_gate(graph: Path) -> None:
    gated = tm(graph, "task", "depends", "SPEC-PLAN2-C", "--add", "SPEC-PLAN-A:REVIEWED")
    assert gated.exit_code != 0
    assert "bare id" in gated.output

    res = tm(graph, "task", "depends", "SPEC-PLAN2-C", "--add", "SPEC-PLAN-A")
    assert res.exit_code == 0, res.output
    assert "SPEC-PLAN2-C depends on: SPEC-PLAN-A" in res.stdout


def test_verify_add_and_run_a_file_check_then_audit_lists_the_writes(graph: Path) -> None:
    (graph / "output.txt").write_text("ok", encoding="utf-8")

    added = tm(
        graph, "verify", "add", "SPEC-PLAN2-C", "--type", "file_exists", "--target", "output.txt"
    )
    assert added.exit_code == 0, added.output
    assert "Added file_exists verification" in added.stdout
    assert "PASS file_exists" in tm_ok(graph, "verify", "run", "SPEC-PLAN2-C").stdout
    assert "spec_add" in tm_ok(graph, "audit", "list").stdout


def test_verify_run_reads_a_branch_ref_before_merge(graph: Path) -> None:
    repo = copy_repo(graph / "origin.git", graph / "myrepo")
    git(repo, "checkout", "-q", "-b", "tm/SPEC-PLAN2-C")
    (repo / "delivered.py").write_text("def deliver():\n    pass\n", encoding="utf-8")
    git(repo, "add", "delivered.py")
    git(repo, "commit", "-q", "-m", "deliver")
    tm_ok(graph, "task", "update", "SPEC-PLAN2-C", "--repo", "myrepo")
    tm_ok(
        graph, "verify", "add", "SPEC-PLAN2-C", "--type", "file_exists", "--target", "delivered.py"
    )

    unmerged = tm_ok(graph, "verify", "run", "SPEC-PLAN2-C")
    assert "PASS file_exists" in unmerged.stdout
    assert "git ref tm/SPEC-PLAN2-C in myrepo" in unmerged.stdout
    on_branch = tm_ok(graph, "verify", "run", "SPEC-PLAN2-C", "--ref", "tm/SPEC-PLAN2-C")
    assert "PASS file_exists" in on_branch.stdout


def test_import_hierarchy_creates_each_node_with_its_section(estate: Path) -> None:
    hierarchy = {
        "spec": {"id": "IMP-SPEC", "title": "Imported Spec", "priority": 70},
        "plans": [
            {
                "id": "IMP-SPEC-PLAN1",
                "title": "Imported Plan 1",
                "tasks": [
                    {
                        "id": "IMP-SPEC-PLAN1-T1",
                        "title": "Imported Task 1",
                        "acceptable_models": ["sonnet"],
                        "sections": [
                            {
                                "section_key": "steps",
                                "header": "## Steps",
                                "content": "- [ ] Step A\n- [ ] Step B",
                            }
                        ],
                    }
                ],
            }
        ],
    }
    json_path = estate / "hierarchy.json"
    json_path.write_text(json.dumps(hierarchy), encoding="utf-8")

    res = tm(estate, "import", "--format", "json", "--file", str(json_path))

    assert res.exit_code == 0, res.output
    assert "created: IMP-SPEC, IMP-SPEC-PLAN1, IMP-SPEC-PLAN1-T1\n" in res.stdout
    assert "Imported Task 1" in tm_ok(estate, "task", "get", "IMP-SPEC-PLAN1-T1").stdout
    assert "Step A" in tm_ok(estate, "section", "get", "IMP-SPEC-PLAN1-T1:steps").stdout


def test_task_update_unset_removes_a_frontmatter_key(graph: Path) -> None:
    tm_ok(graph, "task", "update", "SPEC-PLAN-A", "--set", 'declared_files=["a"]')

    res = tm(graph, "task", "update", "SPEC-PLAN-A", "--unset", "declared_files")

    assert res.exit_code == 0, res.output
    assert "Updated SPEC-PLAN-A" in res.stdout
    doc = tm_json(graph, "task", "get", "SPEC-PLAN-A")
    assert "declared_files" not in doc["frontmatter"]


def test_set_refuses_a_key_that_names_a_node_field(graph: Path) -> None:
    res = tm(graph, "task", "update", "SPEC-PLAN-A", "--set", "target_repo=.")
    assert res.exit_code != 0
    assert "--repo" in res.stderr

    res = tm(graph, "task", "update", "SPEC-PLAN-A", "--set", "status=DONE")
    assert res.exit_code != 0
    assert "tm sets it" in res.stderr

    res = tm(graph, "task", "update", "SPEC-PLAN-A", "--set", "ordinal=3")
    assert res.exit_code != 0
    assert "--order" not in res.stderr
    assert "this command has no option for it" in res.stderr

    for key, named, absent in [
        ("title=x", "TITLE argument", "--title"),
        ("land_order=a", "this command has no option for it", "--land-order"),
    ]:
        res = tm(graph, "task", "add", "V", "--plan", "SPEC-PLAN", "--slug", "t3", "--set", key)
        assert res.exit_code != 0
        assert named in res.stderr
        assert absent not in res.stderr

    res = tm(
        graph, "task", "add", "U", "--plan", "SPEC-PLAN", "--slug", "t2", "--set", "target_repo=."
    )
    assert res.exit_code != 0
    assert "--repo" in res.stderr
    assert tm(graph, "task", "get", "SPEC-PLAN-t2").exit_code != 0

    tm_ok(
        graph,
        "task",
        "update",
        "SPEC-PLAN-A",
        "--set",
        'declared_files=["a"]',
        "--set",
        'review_models=["m"]',
    )
    doc = tm_json(graph, "task", "get", "SPEC-PLAN-A")
    assert doc["target_repo"] is None
    assert doc["frontmatter"] == {"declared_files": ["a"], "review_models": ["m"]}


def test_task_move_reparents_to_another_plan(graph: Path) -> None:
    res = tm(graph, "task", "move", "SPEC-PLAN-A", "--plan", "SPEC-PLAN2")
    assert res.exit_code == 0, res.output
    assert "Moved SPEC-PLAN-A to SPEC-PLAN2" in res.stdout
    assert "SPEC-PLAN-A" not in tm(graph, "plan", "get", "SPEC-PLAN").stdout
    assert "SPEC-PLAN-A" in tm(graph, "plan", "get", "SPEC-PLAN2").stdout

    res = tm(graph, "task", "move", "SPEC-PLAN-A", "--plan", "NOPE")
    assert res.exit_code == 1
    assert "not found" in res.stderr


def test_plan_move_reparents_a_plan_with_its_tasks(graph: Path) -> None:
    res = tm(graph, "plan", "move", "SPEC-PLAN2", "--spec", "SPEC2")
    assert res.exit_code == 0, res.output
    assert "Moved SPEC-PLAN2 to SPEC2" in res.stdout
    assert tm_json(graph, "task", "get", "SPEC-PLAN2-C")["spec_id"] == "SPEC2"
    assert "SPEC-PLAN2" not in tm(graph, "spec", "get", "SPEC").stdout

    res = tm(graph, "plan", "move", "SPEC-PLAN2", "--spec", "NOPE")
    assert res.exit_code == 1
    assert "Spec 'NOPE' not found" in res.stderr


def test_section_remove_deletes_a_section(graph: Path) -> None:
    tm_ok(graph, "section", "set", "SPEC-PLAN-A:steps", "content")

    res = tm(graph, "section", "remove", "SPEC-PLAN-A:steps")
    assert res.exit_code == 0, res.output
    assert "Removed section SPEC-PLAN-A:steps" in res.stdout
    assert tm(graph, "section", "get", "SPEC-PLAN-A:steps").exit_code == 1

    res = tm(graph, "section", "remove", "SPEC-PLAN-A:steps")
    assert res.exit_code == 1
    assert "No section" in res.stderr


def test_section_get_then_set_round_trips_content_byte_identical(graph: Path) -> None:
    """`tm section get` puts its header on stderr so a caller capturing only stdout and
    feeding it straight into `set -f` never folds the header into the content."""
    tm_ok(
        graph,
        "section",
        "set",
        "SPEC-PLAN-A:report",
        "--content",
        "line one\nline two",
        "--header",
        "## Report",
    )
    got = tm(graph, "section", "get", "SPEC-PLAN-A:report")
    assert got.stdout == "line one\nline two"
    assert got.stderr == "## Report\n"

    reread = graph / "reread.txt"
    reread.write_text(got.stdout, encoding="utf-8")
    tm_ok(graph, "section", "set", "SPEC-PLAN-A:report", "--file", str(reread))
    again = tm(graph, "section", "get", "SPEC-PLAN-A:report")
    assert (again.stdout, again.stderr) == (got.stdout, got.stderr)


def test_section_get_piped_into_set_from_stdin_leaves_a_custom_header_and_content_unchanged(
    graph: Path,
) -> None:
    tm_ok(
        graph,
        "section",
        "set",
        "SPEC-PLAN-A:figma",
        "--content",
        "frame — decisão\n",
        "--header",
        "## Frames",
    )
    before = tm(graph, "section", "get", "SPEC-PLAN-A:figma")

    piped = tm(graph, "section", "set", "SPEC-PLAN-A:figma", "--file", "-", stdin=before.stdout)
    after = tm(graph, "section", "get", "SPEC-PLAN-A:figma")

    assert piped.exit_code == 0, piped.output
    assert (after.stdout, after.stderr) == ("frame — decisão\n", "## Frames\n")
    assert (after.stdout, after.stderr) == (before.stdout, before.stderr)


def test_spec_and_plan_list_and_get_show_the_display_beside_the_stored_status(
    graph: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nodes = closed_with_test(create_container(graph)).get(NodeRepository)
    task = nodes.get_node("SPEC2-PLAN3-D")
    assert task is not None
    task.status = Status.COMPLETED
    nodes.save_node(task)
    ops = closed_with_test(create_container(graph)).get(Operations)
    # No repository here for the git check to read: the plan's code counts as still to land.
    monkeypatch.setattr(ops, "nothing_to_land", lambda _container: False)
    roll_up_ancestors(ops, "SPEC2-PLAN3-D")

    plan_row = next(r for r in tm_json(graph, "plan", "list", "--spec", "SPEC2"))
    assert plan_row["state"] == "WAITING_MERGE"
    plan = tm_ok(graph, "plan", "get", "SPEC2-PLAN3").stdout
    assert "Status: IMPLEMENTED" in plan and "State: WAITING_MERGE" in plan
    spec = tm_ok(graph, "spec", "get", "SPEC2").stdout
    assert "Status: READY" in spec and "State: IMPLEMENTING" in spec
    spec_row = next(r for r in tm_json(graph, "spec", "list") if r["id"] == "SPEC2")
    assert spec_row["state"] == "IMPLEMENTING"


def test_plan_list_filters_by_stored_parent_not_id_prefix(graph: Path) -> None:
    nodes = closed_with_test(create_container(graph)).get(NodeRepository)
    # SPEC-PLAN2 shares SPEC's id prefix but SPEC no longer contains it.
    nodes.remove_relation("SPEC", "SPEC-PLAN2", RelationType.CONTAINS)
    # SPEC2-PLAN3 is a real child of SPEC despite an id prefixed for SPEC2.
    nodes.add_relation(
        NodeRelation(source_id="SPEC", target_id="SPEC2-PLAN3", relation_type=RelationType.CONTAINS)
    )

    res = tm_ok(graph, "plan", "list", "--spec", "SPEC")
    assert "SPEC2-PLAN3" in res.stdout
    assert "SPEC-PLAN2" not in res.stdout


def test_task_list_filters_by_stored_parent_not_id_prefix(graph: Path) -> None:
    nodes = closed_with_test(create_container(graph)).get(NodeRepository)
    # SPEC-PLAN-B shares SPEC-PLAN's id prefix but SPEC-PLAN no longer contains it.
    nodes.remove_relation("SPEC-PLAN", "SPEC-PLAN-B", RelationType.CONTAINS)
    # SPEC-PLAN2-C is a real child of SPEC-PLAN despite an id prefixed for SPEC-PLAN2.
    nodes.add_relation(
        NodeRelation(
            source_id="SPEC-PLAN", target_id="SPEC-PLAN2-C", relation_type=RelationType.CONTAINS
        )
    )

    res = tm_ok(graph, "task", "list", "--plan", "SPEC-PLAN")
    assert "SPEC-PLAN2-C" in res.stdout
    assert "SPEC-PLAN-B" not in res.stdout


def test_spec_add_reviews_by_default(estate: Path) -> None:
    for slug, flags in (("ON", []), ("OFF", ["--no-review", "--no-fix"])):
        tm_ok(estate, "spec", "add", "S", "--slug", slug, *flags)
        got = tm_json(estate, "task", "get", slug)
        assert got["review"] is (slug == "ON")
