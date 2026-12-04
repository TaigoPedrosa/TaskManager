import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app

runner = CliRunner()


def _static_data(html: str) -> dict:  # type: ignore[type-arg]
    match = re.search(r"window\.STATIC_DATA = (.*);</script>", html)
    assert match is not None
    return json.loads(match.group(1))  # type: ignore[no-any-return]


def build(root: Path) -> None:
    init = runner.invoke(app, ["init", "--yes", "--name", "A & <b>", "-C", str(root)])
    assert init.exit_code == 0, init.output


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("static-export", build, tmp_path / "estate", base=False)


def export(root: Path) -> str:
    out = root / "export.html"
    res = runner.invoke(app, ["web", "export", "-o", str(out), "-C", str(root)])
    assert res.exit_code == 0, res.output
    return out.read_text(encoding="utf-8")


def test_web_export_embeds_a_decisions_body_with_context_and_options(root: Path) -> None:
    add_res = runner.invoke(
        app,
        [
            "decision",
            "add",
            "Which way?",
            "--slug",
            "way",
            "--context",
            "some context",
            "--option",
            "a|Do X",
            "-C",
            str(root),
        ],
    )
    assert add_res.exit_code == 0, add_res.output

    data = _static_data(export(root))

    body = data["bodies"]["decision-way"]
    assert body["node"]["title"] == "Which way?"
    assert any(s["content"] == "some context" for s in body["sections"])
    options = body["node"]["frontmatter"]["decision"]["options"]
    assert options[0]["label"] == "Do X"


def test_web_export_names_the_project_escaped_and_embeds_the_estate_its_events_and_bodies(
    root: Path,
) -> None:
    assert (
        runner.invoke(app, ["spec", "add", "Ship it", "--slug", "S", "-C", str(root)]).exit_code
        == 0
    )

    html = export(root)
    data = _static_data(html)

    assert "<title>A &amp; &lt;b&gt;</title>" in html
    assert set(data) == {"estate", "events", "bodies"}
    assert set(data["estate"]["nodes"]) == {"S"}
    assert set(data["bodies"]) == {"S"}
    assert data["events"]["total"] == len(data["events"]["events"]) >= 1
    assert "S" in {e["node"] for e in data["events"]["events"]}
