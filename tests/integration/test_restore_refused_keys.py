"""A restore takes a stored key the lock grammar refuses as it was exported, as every other reader
of a node does; the node's own claim and an import of it still refuse the key, naming the node."""

import json
from pathlib import Path
from typing import Any

import pytest
from support.published import publish
from typer.testing import CliRunner, Result

from integration.flow_estate import based, copied
from taskmanager.cli.main import app

REFUSED_KEYS = ["/abs/x.py", "../up.py"]


def _tm(root: Path, *args: str, stdin: str | None = None) -> Result:
    return CliRunner().invoke(app, [*args, "-C", str(root)], input=stdin)


def _document(frontmatter: dict[str, Any]) -> dict[str, Any]:
    return {
        "spec": {"id": "S", "title": "S"},
        "plans": [
            {
                "id": "S-P",
                "title": "S-P",
                "tasks": [
                    {
                        "id": "BAD",
                        "title": "BAD",
                        "target_repo": "core",
                        "frontmatter": frontmatter,
                    }
                ],
            }
        ],
    }


def _build(root: Path) -> None:
    publish(root / "core", {"ok.py": "x = 1\n"})
    done = _tm(root, "import", stdin=json.dumps(_document({"declared_files": ["ok.py"]})))
    assert done.exit_code == 0, done.output


def _exported(tmp_path: Path) -> Path:
    source = copied("restore-refused-key", _build, tmp_path / "source")
    out = tmp_path / "export"
    done = _tm(source, "export", str(out))
    assert done.exit_code == 0, done.output
    return out


def _task(doc: dict[str, Any]) -> dict[str, Any]:
    task: dict[str, Any] = doc["plans"][0]["tasks"][0]
    return task


def _rewrite(out: Path, edit: Any) -> None:
    plan_file = out / "S-P.json"
    doc = json.loads(plan_file.read_text())
    edit(_task(doc))
    plan_file.write_text(json.dumps(doc))


def _restored(tmp_path: Path, out: Path) -> tuple[Path, dict[str, Any]]:
    fresh = based(tmp_path / "fresh")
    restored = _tm(fresh, "restore", str(out))
    assert restored.exit_code == 0, restored.output
    got = _tm(fresh, "task", "get", "BAD", "--json")
    assert got.exit_code == 0, got.output
    return fresh, json.loads(got.stdout)


@pytest.mark.parametrize("field", ["declared_files", "shared_files"])
@pytest.mark.parametrize("key", REFUSED_KEYS)
def test_restore_takes_a_refused_key_as_stored_and_the_claim_and_import_refuse_it(
    tmp_path: Path, key: str, field: str
) -> None:
    out = _exported(tmp_path)

    frontmatter: dict[str, Any] = {"declared_files": [], field: [key]}

    def put(task: dict[str, Any]) -> None:
        task["frontmatter"].update(frontmatter)

    _rewrite(out, put)

    fresh, got = _restored(tmp_path, out)
    assert got["frontmatter"][field] == [key]
    claim = _tm(fresh, "task", "start", "BAD", "--agent", "a", "--session", "s")
    assert claim.exit_code != 0
    assert "BAD" in claim.output and key in claim.output
    assert "Traceback" not in claim.output
    imported = _tm(
        based(tmp_path / "importing"), "import", stdin=json.dumps(_document(frontmatter))
    )
    assert imported.exit_code != 0
    assert "BAD" in imported.output and key in imported.output


@pytest.mark.parametrize("key", REFUSED_KEYS)
def test_restore_takes_a_file_row_on_a_refused_path_as_stored(tmp_path: Path, key: str) -> None:
    out = _exported(tmp_path)

    def put(task: dict[str, Any]) -> None:
        task["verifications"] = [{"verification_type": "file_exists", "target_path": key}]

    _rewrite(out, put)

    _, got = _restored(tmp_path, out)
    rows = [(v["type"], v["target_path"]) for v in got["verifications"]]
    assert ("file_exists", key) in rows
