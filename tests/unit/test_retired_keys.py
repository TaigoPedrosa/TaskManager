import json
from pathlib import Path

import pytest
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.renderers.importers import BulkImporter

SPEC = {"id": "S", "title": "S"}
TASK = "S-P-a"
REPLACEMENTS = {
    "attestation": "`tm verify add`",
    "gate_lane": "`gateLane`",
    "soft_depends_on": "`depends_on`",
}


def tm(root: Path, *args: str, stdin: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(app, [*args, "-C", str(root)], input=stdin)
    return result.exit_code, " ".join(result.output.split())


def repo(root: Path) -> NodeRepository:
    return NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))


def plan_of(task: dict) -> dict:
    return {"spec": SPEC, "plans": [{"id": "S-P", "title": "P", "tasks": [task]}]}


@pytest.fixture
def root(estate: Path) -> Path:
    BulkImporter(repo(estate)).import_dict(plan_of({"id": TASK, "title": "a"}))
    return estate


def test_a_section_set_of_an_attestation_is_refused_naming_the_check(root: Path) -> None:
    code, output = tm(root, "section", "set", f"{TASK}:Attestation", "done")

    assert code == 1
    assert REPLACEMENTS["attestation"] in output
    assert repo(root).get_section(TASK, "Attestation") is None


def test_a_section_append_of_an_attestation_is_refused(root: Path, tmp_path: Path) -> None:
    entry = tmp_path / "entry.md"
    entry.write_text("done", encoding="utf-8")

    code, output = tm(root, "section", "append", f"{TASK}:attestation", "-f", str(entry))

    assert code == 1
    assert REPLACEMENTS["attestation"] in output
    assert repo(root).get_section(TASK, "attestation") is None


@pytest.mark.parametrize("key", ["gate_lane", "soft_depends_on"])
def test_a_task_update_of_a_retired_key_is_refused_and_writes_nothing(root: Path, key: str) -> None:
    code, output = tm(root, "task", "update", TASK, "--set", f"{key}=x")

    assert code == 1
    assert REPLACEMENTS[key] in output
    assert key not in repo(root).get_node(TASK).frontmatter


def test_an_import_of_a_retired_section_or_key_is_refused_and_writes_nothing(root: Path) -> None:
    task = {
        "id": "S-P-b",
        "title": "b",
        "frontmatter": {"gate_lane": "x", "soft_depends_on": ["S-P-a"]},
        "sections": [{"key": "attestation", "content": "ok"}],
    }

    code, output = tm(root, "import", stdin=json.dumps(plan_of(task)))

    assert code == 1
    assert all(replacement in output for replacement in REPLACEMENTS.values())
    assert repo(root).get_node("S-P-b") is None


def test_an_import_naming_sections_by_key_refuses_an_attestation(root: Path) -> None:
    task = {"id": "S-P-b", "title": "b", "sections": {"attestation": "ok"}}

    code, output = tm(root, "import", stdin=json.dumps(plan_of(task)))

    assert code == 1
    assert REPLACEMENTS["attestation"] in output
    assert repo(root).get_node("S-P-b") is None


def test_an_import_of_other_sections_and_keys_is_taken(root: Path) -> None:
    task = {
        "id": "S-P-b",
        "title": "b",
        "frontmatter": {"note": "x"},
        "sections": [{"key": "context", "content": "ok"}],
    }

    code, _ = tm(root, "import", stdin=json.dumps(plan_of(task)))

    assert code == 0
    assert repo(root).get_node("S-P-b").frontmatter == {"note": "x"}


def test_restore_skips_each_retired_kind_and_prints_one_line_for_it(
    root: Path, tmp_path: Path
) -> None:
    out = tmp_path / "export"
    assert tm(root, "export", str(out))[0] == 0
    file = out / "S-P.json"
    doc = json.loads(file.read_text())
    task = doc["plans"][0]["tasks"][0]
    task["frontmatter"] = {**task["frontmatter"], "gate_lane": "x", "soft_depends_on": ["y"]}
    task["sections"] = [
        *task["sections"],
        {"key": "attestation", "ordinal": 9, "header": "## Attestation", "content": "ok"},
    ]
    other = dict(doc["plans"][0], id="S-P2", tasks=[])
    other["sections"] = [{"key": "Attestation", "ordinal": 1, "header": "h", "content": "c"}]
    doc["plans"].append(other)
    file.write_text(json.dumps(doc))
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = tm(fresh, "restore", str(out))

    assert code == 0, output
    assert "skipped 2 attestation section tm no longer keeps" in output
    assert "skipped 1 gate_lane key tm no longer keeps" in output
    assert "skipped 1 soft_depends_on key tm no longer keeps" in output
    restored = repo(fresh).get_node(TASK)
    assert not {"gate_lane", "soft_depends_on"} & set(restored.frontmatter)
    assert repo(fresh).get_section(TASK, "attestation") is None


def test_restore_of_an_export_without_retired_kinds_prints_no_skip_line(
    root: Path, tmp_path: Path
) -> None:
    out = tmp_path / "export"
    assert tm(root, "export", str(out))[0] == 0
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = tm(fresh, "restore", str(out))

    assert code == 0, output
    assert "skipped" not in output


def test_verify_run_with_no_rows_no_longer_offers_to_attest(root: Path) -> None:
    code, output = tm(root, "verify", "run", TASK)

    assert code in (1, 2)
    assert "attest" not in output
