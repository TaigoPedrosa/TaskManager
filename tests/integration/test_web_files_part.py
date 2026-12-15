"""The web Files part read back from keys `tm import` wrote: one row per file, each scope with
its mode."""

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.published import publish
from typer.testing import CliRunner

from integration.flow_estate import copied
from taskmanager.cli.main import app
from taskmanager.web.app import create_app

DOCUMENT = {
    "spec": {"id": "S", "title": "S"},
    "plans": [
        {
            "id": "S-P",
            "title": "S-P",
            "tasks": [
                {
                    "id": "T",
                    "title": "T",
                    "target_repo": "core",
                    "frontmatter": {
                        "declared_files": ["src/conf.py::Config.retries", "docs/guide.md#Use/Set"],
                        "shared_files": ["src/conf.py::Config", "src/new.py"],
                    },
                    "verifications": [{"type": "file_exists", "target_path": "out.txt"}],
                }
            ],
        }
    ],
}


def _import(root: Path) -> None:
    publish(
        root / "core",
        {"src/conf.py": "class Config:\n    pass\n", "docs/guide.md": "# Use/Set\n"},
    )
    done = CliRunner().invoke(app, ["import", "-C", str(root)], input=json.dumps(DOCUMENT))
    assert done.exit_code == 0, done.output


@pytest.fixture(scope="module")
def files(tmp_path_factory: pytest.TempPathFactory) -> Any:
    root = copied("web-files-part", _import, tmp_path_factory.mktemp("files") / "estate")
    with TestClient(create_app(root)) as client:
        response = client.get("/api/estate")
    assert response.status_code == 200, response.text
    return response.json()["nodes"]["T"]["files"]


def test_each_file_is_one_row_with_every_scope_and_mode_the_keys_name(files: Any) -> None:
    assert files == [
        ["src/conf.py", False, [["::Config.retries", "exclusive"], ["::Config", "shared"]]],
        ["docs/guide.md", False, [["#Use/Set", "exclusive"]]],
        ["src/new.py", True, [["", "shared"]]],
        ["out.txt", True, [["", "exclusive"]]],
    ]
