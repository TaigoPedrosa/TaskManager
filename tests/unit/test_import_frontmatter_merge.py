import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.renderers.importers import BulkImporter

runner = CliRunner()


def _estate(tmp_path: Path) -> Path:
    root = tmp_path / "estate"
    root.mkdir()
    assert runner.invoke(app, ["init", "-C", str(root)]).exit_code == 0
    result = runner.invoke(
        app, ["spec", "add", "x", "--slug", "S", "--land-on", "release/9.9", "-C", str(root)]
    )
    assert result.exit_code == 0, result.output
    return root


def _import(root: Path, frontmatter: dict[str, Any]) -> None:
    doc = {
        "spec": {"id": "S", "frontmatter": frontmatter},
        "plans": [{"id": "S-P1", "title": "P1"}],
    }
    path = root.parent / "doc.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    result = runner.invoke(app, ["import", "-f", str(path), "-C", str(root)])
    assert result.exit_code == 0, result.output


def _frontmatter(root: Path) -> dict[str, Any]:
    node = NodeRepository(DatabaseManager(root / ".taskmanager")).get_node("S")
    assert node is not None
    return node.frontmatter


def test_a_document_naming_one_key_keeps_the_others(tmp_path: Path) -> None:
    root = _estate(tmp_path)
    assert _frontmatter(root)["land_on"] == "release/9.9"
    _import(root, {"commit": {".": "feat(S): x"}})
    stored = _frontmatter(root)
    assert stored["land_on"] == "release/9.9"
    assert stored["commit"] == {".": "feat(S): x"}
    shown = runner.invoke(app, ["task", "get", "S", "--yaml", "-C", str(root)]).output
    assert "lands_on: release/9.9" in shown


def test_a_named_key_replaces_and_null_removes(tmp_path: Path) -> None:
    root = _estate(tmp_path)
    _import(root, {"land_on": "release/1.0", "commit": {".": "a"}})
    assert _frontmatter(root)["land_on"] == "release/1.0"
    _import(root, {"commit": None})
    stored = _frontmatter(root)
    assert "commit" not in stored
    assert stored["land_on"] == "release/1.0"


def test_a_restore_stores_the_frontmatter_exactly(tmp_path: Path) -> None:
    root = _estate(tmp_path)
    repo = NodeRepository(DatabaseManager(root / ".taskmanager"))
    BulkImporter(repo).import_dict(
        {"spec": {"id": "S", "title": "x", "frontmatter": {"commit": {".": "c"}}}},
        restoring=True,
    )
    assert _frontmatter(root) == {"commit": {".": "c"}}
