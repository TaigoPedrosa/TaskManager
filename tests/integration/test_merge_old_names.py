"""A retired land spelling, given at any input surface, is answered as a made-up name is, and the
answer names no new spelling."""

import json
import re
import shutil
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.web.app import create_app

runner = CliRunner()
WIDE = {"COLUMNS": "200"}
NEW_SPELLINGS = ("merge_on", "merge_order", "after_merge", "tm merge", "DONE")
# A parser that refuses a name lists the names it takes, and the new spellings are among them.
VALID_VALUES = re.compile(r" is not one of .*| \(valid keys: .*", re.DOTALL)


def tm(root: Path, *args: str, stdin: str | None = None) -> tuple[int, str]:
    res = runner.invoke(app, [*args, "--path", str(root)], env=WIDE, input=stdin)
    return res.exit_code, res.output


# The parser's closest-name guess depends on the spelling's letters, not on whether it is retired.
SUGGESTION = re.compile(r" ?(Did you mean .*?\?|\(Possible options?: .*?\))")


def squashed(text: str) -> str:
    return SUGGESTION.sub("", re.sub(r"[\s│╭╮╰╯─]+", " ", text)).strip()


def refusal(root: Path, old: str, made_up: str, *args: str, stdin: str | None = None) -> str:
    """The error `old` earns, after proving it is the error `made_up` earns in its place."""

    def swap(spelling: str) -> list[str]:
        return [a.replace("OLD", spelling) for a in args]

    old_code, old_out = tm(root, *swap(old), stdin=stdin and stdin.replace("OLD", old))
    new_code, new_out = tm(root, *swap(made_up), stdin=stdin and stdin.replace("OLD", made_up))
    assert old_code != 0, old_out
    assert (old_code, squashed(old_out).replace(old, made_up)) == (new_code, squashed(new_out))
    return squashed(old_out)


def names_no_new_spelling(text: str) -> None:
    named = VALID_VALUES.sub("", text)
    for spelling in NEW_SPELLINGS:
        assert spelling not in named, text


@pytest.fixture
def chained(estate: Path) -> Path:
    for args in (
        ("spec", "add", "Spec", "--slug", "S", "--no-review", "--no-fix"),
        ("plan", "add", "Plan", "--spec", "S", "--slug", "P"),
        ("task", "add", "Task", "--plan", "S-P", "--slug", "T"),
    ):
        assert tm(estate, *args)[0] == 0
    return estate


def test_a_retired_flag_is_an_unknown_option(chained: Path) -> None:
    for args in (
        ("spec", "add", "X", "--slug", "X", "--OLD", "main"),
        ("task", "update", "S-P-T", "--OLD", "1"),
    ):
        names_no_new_spelling(refusal(chained, "land-on", "zzz-on", *args))
        names_no_new_spelling(refusal(chained, "land-order", "zzz-order", *args))
    assert tm(chained, "task", "get", "X")[0] == 1


def test_a_retired_command_is_an_unknown_command(chained: Path) -> None:
    names_no_new_spelling(refusal(chained, "land", "zzz", "OLD", "start", "S-P-T"))


def test_a_retired_condition_stage_is_an_unknown_stage(chained: Path) -> None:
    add = ("task", "condition", "add", "S-P-T", "--needs", "x", "--command", "true")
    names_no_new_spelling(refusal(chained, "landing", "zzz", *add, "--stage", "OLD"))


def test_a_retired_status_is_an_unknown_status(chained: Path) -> None:
    names_no_new_spelling(
        refusal(chained, "COMPLETED", "ZZZ", "task", "reset", "S-P-T", "--to", "OLD")
    )


def test_a_retired_frontmatter_key_is_refused_where_it_is_written(chained: Path) -> None:
    for command in (
        ("task", "update", "S-P-T", "--set", "land_on=x"),
        ("task", "add", "Y", "--plan", "S-P", "--slug", "Y", "--set", "land_on=x"),
    ):
        code, out = tm(chained, *command)
        assert code == 1, out
        assert "`land_on` is not a key tm keeps" in out
        names_no_new_spelling(out)
    assert tm(chained, "task", "get", "S-P-Y")[0] == 1


def test_a_retired_config_key_is_an_extra_input(chained: Path) -> None:
    config = chained / ".taskmanager" / "config.yaml"
    pristine = config.read_text()

    def with_hook(name: str) -> None:
        config.write_text(pristine.replace("    gates:", f"    {name}: echo hi\n    gates:"))

    with_hook("after_land")
    old_code, old_out = tm(chained, "config", "get", "repos")
    with_hook("after_zzz")
    new_code, new_out = tm(chained, "config", "get", "repos")
    assert old_code != 0
    assert (old_code, squashed(old_out).replace("after_land", "after_zzz")) == (
        new_code,
        squashed(new_out),
    )
    names_no_new_spelling(squashed(old_out))


def test_an_import_document_with_a_retired_key_or_stage_is_refused_as_an_unknown_one(
    chained: Path,
) -> None:
    node: dict[str, object] = {"id": "S-P-T", "kind": "task", "OLD": "x"}
    for old, made_up in (("land_on", "zzz_on"), ("land_order", "zzz_order")):
        doc = json.dumps({"tasks": [node]})
        names_no_new_spelling(refusal(chained, old, made_up, "import", stdin=doc))
    condition = {"needs": "x", "command": "true", "stage": "OLD"}
    doc = json.dumps({"tasks": [{"id": "S-P-T", "kind": "task", "conditions": [condition]}]})
    names_no_new_spelling(refusal(chained, "landing", "zzz", "import", stdin=doc))
    dep = {"id": "S-P", "stage": "OLD"}
    doc = json.dumps({"tasks": [{"id": "S-P-T", "kind": "task", "depends_on": [dep]}]})
    names_no_new_spelling(refusal(chained, "landing", "zzz", "import", stdin=doc))


def test_an_import_document_with_a_retired_frontmatter_key_is_refused(chained: Path) -> None:
    doc = json.dumps({"spec": {"id": "S", "kind": "spec", "frontmatter": {"land_on": "x"}}})
    code, out = tm(chained, "import", stdin=doc)
    assert code == 1, out
    assert "`land_on` is not a key tm keeps" in out
    names_no_new_spelling(squashed(out))


@pytest.fixture
def web(chained: Path, tmp_path: Path) -> Generator[TestClient]:
    copy = tmp_path / "web-estate"
    shutil.copytree(chained, copy, symlinks=True)
    with TestClient(create_app(copy)) as client:
        yield client


def test_a_web_write_with_a_retired_field_is_answered_as_with_a_made_up_one(
    web: TestClient,
) -> None:
    for old, made_up in (("land_on", "zzz_on"), ("land_order", "zzz_order")):
        answers = []
        for field in (old, made_up):
            res = web.patch("/api/nodes/S", json={field: "x"})
            answers.append((res.status_code, res.text.replace(field, "FIELD")))
        assert answers[0] == answers[1]
        assert answers[0][0] >= 400
        names_no_new_spelling(answers[0][1])
    for slug, field in (("R1", "land_on"), ("R2", "land_order"), ("R3", "zzz_on")):
        res = web.post("/api/specs", json={"title": slug, "slug": slug, field: "x"})
        assert res.status_code == 201, res.text
        node = web.get(f"/api/nodes/{slug}").json()["node"]
        assert node["frontmatter"] == {}
