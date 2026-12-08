"""Commands refuse or print what they were given instead of writing blanks or garbling output."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.commands.import_ import _parse_import
from taskmanager.cli.main import app
from taskmanager.core.enums import ImportFormat

pytest_plugins = ["integration.cli_graph"]

runner = CliRunner()


def test_section_set_without_content_refuses_and_keeps_the_section(graph: Path) -> None:
    runner.invoke(app, ["section", "set", "SPEC-PLAN-A:steps", "keep", "-C", str(graph)])

    res = runner.invoke(app, ["section", "set", "SPEC-PLAN-A:steps", "-C", str(graph)])

    assert res.exit_code == 1, res.output
    got = runner.invoke(app, ["section", "get", "SPEC-PLAN-A:steps", "-C", str(graph)])
    assert got.stdout == "keep"


def test_section_set_with_an_explicit_empty_content_still_clears_it(graph: Path) -> None:
    runner.invoke(app, ["section", "set", "SPEC-PLAN-A:steps", "keep", "-C", str(graph)])

    res = runner.invoke(
        app, ["section", "set", "SPEC-PLAN-A:steps", "--content", "", "-C", str(graph)]
    )

    assert res.exit_code == 0, res.output
    assert (
        runner.invoke(app, ["section", "get", "SPEC-PLAN-A:steps", "-C", str(graph)]).stdout == ""
    )


def test_section_get_of_an_unknown_node_prints_a_markup_looking_id_verbatim(graph: Path) -> None:
    res = runner.invoke(app, ["section", "get", "[x]", "-C", str(graph)])

    assert res.exit_code == 1, res.output
    assert "'[x]'" in res.output


def test_verify_run_with_json_and_no_verifications_keeps_stdout_empty(graph: Path) -> None:
    res = runner.invoke(app, ["verify", "run", "SPEC-PLAN2-C", "--json", "-C", str(graph)])

    assert res.exit_code == 2, res.output
    assert res.stdout == ""


def test_markdown_import_reads_the_frontmatter_and_ignores_a_dashed_value() -> None:
    content = "---\nspec:\n  id: S\n  title: a ---\n---\n"

    assert _parse_import(content, ImportFormat.MARKDOWN) == {"spec": {"id": "S", "title": "a ---"}}


def test_markdown_import_with_a_body_refuses_instead_of_dropping_it() -> None:
    with pytest.raises(ValueError, match="only the frontmatter"):
        _parse_import("---\nspec: {id: S, title: t}\n---\n\nthe spec text\n", ImportFormat.MARKDOWN)


@pytest.mark.parametrize(
    "content", ["spec: {}\n", "---\nspec: {}\n", ""], ids=["none", "open", "empty"]
)
def test_markdown_import_without_a_closed_frontmatter_block_refuses(content: str) -> None:
    with pytest.raises(ValueError, match="frontmatter block"):
        _parse_import(content, ImportFormat.MARKDOWN)


def test_markdown_import_through_the_command_refuses_a_body(graph: Path) -> None:
    doc = graph / "s.md"
    doc.write_text("---\nspec: {id: S2, title: t}\n---\ntext\n", encoding="utf-8")

    res = runner.invoke(app, ["import", "-f", str(doc), "-C", str(graph)])

    assert res.exit_code == 1, res.output
    listed = json.loads(runner.invoke(app, ["spec", "list", "--json", "-C", str(graph)]).stdout)
    assert "S2" not in json.dumps(listed)
