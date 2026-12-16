import json
from pathlib import Path
from typing import Any

from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.renderers.importers import BulkImporter

runner = CliRunner()


def _specced(root: Path) -> Path:
    result = runner.invoke(
        app, ["spec", "add", "x", "--slug", "S", "--merge-on", "release/9.9", "-C", str(root)]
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
    node = NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager"))).get_node("S")
    assert node is not None
    return node.frontmatter


def test_a_document_naming_one_key_keeps_the_others(estate: Path) -> None:
    root = _specced(estate)
    assert _frontmatter(root)["merge_on"] == "release/9.9"
    _import(root, {"commit": {".": "feat(S): x"}})
    stored = _frontmatter(root)
    assert stored["merge_on"] == "release/9.9"
    assert stored["commit"] == {".": "feat(S): x"}
    shown = runner.invoke(app, ["task", "get", "S", "--yaml", "-C", str(root)]).output
    assert "merges_on: release/9.9" in shown


def test_a_named_key_replaces_and_null_removes(estate: Path) -> None:
    root = _specced(estate)
    _import(root, {"merge_on": "release/1.0", "commit": {".": "a"}})
    assert _frontmatter(root)["merge_on"] == "release/1.0"
    _import(root, {"commit": None})
    stored = _frontmatter(root)
    assert "commit" not in stored
    assert stored["merge_on"] == "release/1.0"


def test_a_restore_stores_the_frontmatter_exactly(estate: Path) -> None:
    root = _specced(estate)
    repo = NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    BulkImporter(repo).restore(
        [{"spec": {"id": "S", "title": "x", "frontmatter": {"commit": {".": "c"}}}}]
    )
    assert _frontmatter(root) == {"commit": {".": "c"}}
