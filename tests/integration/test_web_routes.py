"""The page is served at every view path the router writes, and nothing else is shadowed."""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from taskmanager.web.app import create_app


@pytest.fixture(scope="module")
def client(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    root = tmp_path_factory.mktemp("routes") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    with TestClient(create_app(root)) as shared:
        yield shared


@pytest.mark.parametrize(
    "path", ["/", "/now", "/decisions", "/specs", "/map", "/stats", "/timeline"]
)
def test_each_view_path_serves_the_page(client: TestClient, path: str) -> None:
    res = client.get(path)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert '<main id="main">' in res.text


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/now/S1-P1-T1", "/now?item=S1-P1-T1"),
        ("/decisions/decision-D1", "/decisions?item=decision-D1"),
        ("/specs/a%20b%3Fc%23d%26e", "/specs?item=a%20b%3Fc%23d%26e"),
        ("/decisions/team/pick", "/decisions?item=team%2Fpick"),
    ],
)
def test_an_item_path_redirects_to_the_view_with_the_id_encoded(
    client: TestClient, path: str, location: str
) -> None:
    res = client.get(path, follow_redirects=False)
    assert res.status_code == 307
    assert res.headers["location"] == location


def test_the_api_is_not_shadowed(client: TestClient) -> None:
    res = client.get("/api/estate")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/json"
    assert isinstance(res.json()["nodes"], dict)


@pytest.mark.parametrize(
    "path",
    [
        "/nope",
        "/nope/X",
        "/document",
        "/graph/S1",
        "/api/nope",
        "/api/nodes",
        "/api/statuses",
        "/api/meta",
        "/api/waves",
    ],
)
def test_any_other_path_is_404(client: TestClient, path: str) -> None:
    assert client.get(path, follow_redirects=False).status_code == 404
