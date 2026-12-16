"""The worked example in `tm guide plan` is executable documentation: it is imported here by the
real CLI, so a guide that drifts from the importer reddens rather than misleading its reader."""

import json
import os
import re
import subprocess
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml
from support.proofs import prove_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.verification import VerificationEngine
from taskmanager.renderers.importers.verifications import VerificationParsing

runner = CliRunner()

EXAMPLE_BLOCK = re.compile(r"<!-- tm:example -->\s*```yaml\n(.*?)```", re.DOTALL)

EXPECTED_TASKS = {
    "NOTIFY-EMAIL-SENDER",
    "NOTIFY-EMAIL-TEMPLATES",
    "NOTIFY-EMAIL-API",
}


def _example_document() -> str:
    guide = files("taskmanager").joinpath("guides/plan.md").read_text(encoding="utf-8")
    match = EXAMPLE_BLOCK.search(guide)
    assert match is not None, "plan.md carries no `<!-- tm:example -->` yaml block"
    body = match.group(1)
    assert body.strip(), "the marked example block is empty"
    return body


def _run(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, f"{args} exited {result.exit_code}:\n{result.output}"
    return result.output


def _imported_root(tmp_path: Path) -> Path:
    """`tmp_path` is a copy of the `tm init` estate."""
    document = tmp_path / "plan.yaml"
    document.write_text(_example_document(), encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path / "backend")], check=True)
    _run("config", "set", "repos.backend.gates.main.command", "true", "-C", str(tmp_path))
    _run(
        "config",
        "set",
        "repos.backend.gates.main.failing_pattern",
        r"^(FAIL \S+)$",
        "-C",
        str(tmp_path),
    )
    _run("import", "--format", "yaml", "-f", str(document), "-C", str(tmp_path))
    prove_estate(tmp_path)
    return tmp_path


def _yaml(*args: str) -> Any:
    return yaml.safe_load(_run(*args))


def test_the_example_document_is_the_shape_the_importer_reads() -> None:
    doc = yaml.safe_load(_example_document())
    assert set(doc) == {"spec", "plans"}
    tasks = [t for plan in doc["plans"] for t in plan["tasks"]]
    assert {t["id"] for t in tasks} == EXPECTED_TASKS


def test_the_example_imports_the_documented_nodes(fresh_estate: Path) -> None:
    root = _imported_root(fresh_estate)

    specs = _yaml("spec", "list", "--yaml", "-C", str(root))
    plans = _yaml("plan", "list", "--yaml", "-C", str(root))
    tasks = _yaml("task", "list", "--yaml", "-C", str(root))

    assert [s["id"] for s in specs] == ["NOTIFY"]
    assert [p["id"] for p in plans] == ["NOTIFY-EMAIL"]
    assert {t["id"] for t in tasks} == EXPECTED_TASKS


def test_the_example_imports_the_documented_dependency_edges(fresh_estate: Path) -> None:
    root = _imported_root(fresh_estate)

    edges = {
        task_id: {
            d["id"] for d in _yaml("task", "get", task_id, "--yaml", "-C", str(root))["depends_on"]
        }
        for task_id in sorted(EXPECTED_TASKS)
    }

    assert edges == {
        "NOTIFY-EMAIL-SENDER": set(),
        "NOTIFY-EMAIL-TEMPLATES": set(),
        "NOTIFY-EMAIL-API": {"NOTIFY-EMAIL-SENDER", "NOTIFY-EMAIL-TEMPLATES"},
    }


def test_the_example_imports_the_documented_flags(fresh_estate: Path) -> None:
    root = _imported_root(fresh_estate)

    def flags(node_id: str) -> tuple[object, object, object]:
        doc = _yaml("task", "get", node_id, "--yaml", "-C", str(root))
        return doc["review"], doc["fix"], doc["merge"]

    assert flags("NOTIFY") == (True, True, "spec")
    # The spec's one review of its merge covers every plan and task under it.
    assert flags("NOTIFY-EMAIL") == (False, False, "parent")
    assert flags("NOTIFY-EMAIL-SENDER") == (False, False, "parent")
    assert flags("NOTIFY-EMAIL-TEMPLATES") == (False, False, "parent")
    assert flags("NOTIFY-EMAIL-API") == (False, False, "parent")


def test_every_example_node_merges_onto_the_spec_s_merge_on(fresh_estate: Path) -> None:
    merge_on = yaml.safe_load(_example_document())["spec"]["frontmatter"]["merge_on"]
    guide = files("taskmanager").joinpath("guides/plan.md").read_text(encoding="utf-8")
    assert f"the spec merges onto its `merge_on`, `{merge_on}`, as one commit" in guide
    root = _imported_root(fresh_estate)

    merges_on = {
        node_id: _yaml("task", "get", node_id, "--yaml", "-C", str(root))["merges_on"]
        for node_id in ("NOTIFY", "NOTIFY-EMAIL", *sorted(EXPECTED_TASKS))
    }

    assert merges_on == dict.fromkeys(merges_on, merge_on)


def test_discovery_offers_the_tasks_the_guide_says_it_offers_first(fresh_estate: Path) -> None:
    root = _imported_root(fresh_estate)

    output = _run(
        "wave",
        "discover",
        "--session",
        "guide-example",
        "-C",
        str(root),
    )

    payload = json.loads(output.splitlines()[0])
    assert sorted((node["id"], node["action"]) for node in payload["chosen"]) == [
        ("NOTIFY-EMAIL-SENDER", "implement"),
        ("NOTIFY-EMAIL-TEMPLATES", "implement"),
    ]


def test_re_importing_the_untouched_example_changes_nothing(fresh_estate: Path) -> None:
    root = _imported_root(fresh_estate)

    def snapshot(name: str) -> dict[str, str]:
        out = root / name
        _run("export", str(out), "-C", str(root))
        written = sorted(out.glob("*.json"))
        assert written, "export wrote no files"
        return {p.name: p.read_text(encoding="utf-8") for p in written}

    before = snapshot("export-before")
    _run("import", "--format", "yaml", "-f", str(root / "plan.yaml"), "-C", str(root))
    after = snapshot("export-after")

    assert before == after


def _example_checks(label_suffix: str) -> list[tuple[str, str]]:
    doc = yaml.safe_load(_example_document())
    return [
        (task["target_repo"], v["expected_pattern"])
        for plan in doc["plans"]
        for task in plan["tasks"]
        for v in task.get("verifications", [])
        if v["type"] == "test_command" and v["target_path"].endswith(label_suffix)
    ]


def _example_test_commands() -> list[tuple[str, str, str]]:
    return [(repo, command, command.split()[-2]) for repo, command in _example_checks("-suite")]


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _commit_tests(repo: Path, paths: list[str], body: str, branch: str) -> None:
    for rel in paths:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(body, encoding="utf-8")
    _git(repo, "checkout", "-q", "-B", branch)
    _git(repo, "add", *paths)
    _git(repo, "commit", "-q", "-m", branch)


def test_every_example_test_command_is_a_tree_row_that_runs_the_ref_in_its_target_repo(
    tmp_path: Path,
) -> None:
    """A landing runs each row with its cwd at a worktree of the target repository at the ref, so
    the command names the repository's own test file and reads nothing else."""
    commands = _example_test_commands()
    assert len(commands) == 3
    doc = yaml.safe_load(_example_document())
    rows = [
        v
        for plan in doc["plans"]
        for task in plan["tasks"]
        for v in task["verifications"]
        if v["type"] == "test_command"
    ]
    assert [v.get("tree") for v in rows] == [True, True, True]
    repo = tmp_path / "backend"
    repo.mkdir()
    _git(repo, "init", "-q")
    paths = [path for _, _, path in commands]
    _commit_tests(repo, paths, "def test_holds():\n    pass\n", "green")
    _commit_tests(repo, paths, "def test_holds():\n    assert False\n", "red")

    engine = VerificationEngine(tmp_path)
    for target_repo, command, _ in commands:
        assert target_repo == "backend"
        row = VerificationParsing._parse_verification(
            "T",
            {
                "type": "test_command",
                "target_path": "row",
                "expected_pattern": command,
                "tree": True,
            },
        )
        exits = {
            ref: engine.verify_assertion(row, target_repo, ref).passed for ref in ("green", "red")
        }
        assert exits == {"green": True, "red": False}, (command, exits)
