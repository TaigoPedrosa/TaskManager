"""The guides an agent reads in a sparse worktree name the key, the cone commands and their order."""

import re
from importlib.resources import files
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from taskmanager.cli.main import app

README = Path(__file__).resolve().parents[2] / "README.md"


def _rendered(topic: str) -> str:
    result = CliRunner().invoke(app, ["guide", topic])
    assert result.exit_code == 0, result.output
    return result.output


def _in_order(text: str, *needles: str) -> None:
    at = -1
    for needle in needles:
        at = text.find(needle, at + 1)
        assert at >= 0, needle


def test_the_overview_names_the_sparse_key_and_the_claims_sparse_map() -> None:
    text = _rendered("overview")
    remote = text.index("`repos.<repo>.remote` names")
    after = text[remote:]
    _in_order(
        after,
        "repos.<repo>.sparse",
        "repos...sparse",
        "{key}",
        "plan",
        "spec",
        "dropped",
        "git 2.37",
    )
    assert "root of the repository" in after or "files at the repository's root" in after
    printout = next(p for p in text.split("\n") if p.startswith("The printout also names"))
    assert "`sparse`" in printout


def test_the_implement_claim_sample_holds_a_sparse_key() -> None:
    text = _rendered("implement")
    sample = re.search(r"```yaml\n(action: implement\n.*?)```", text, re.DOTALL)
    assert sample is not None
    assert "sparse" in yaml.safe_load(sample.group(1))


@pytest.mark.parametrize("topic", ["implement", "fix"])
def test_implement_and_fix_name_sparse_checkout_add(topic: str) -> None:
    text = _rendered(topic)
    assert "git sparse-checkout list" in text
    assert "git sparse-checkout add <dir>" in text
    told = re.findall(r"(?<!never )run `git sparse-checkout (?:set|disable)", text)
    assert told == []


def test_merge_names_add_sparse() -> None:
    assert "git add --sparse <path>" in _rendered("merge")


def test_the_review_guide_runs_sparse_checkout_set_between_its_add_and_its_reset() -> None:
    text = _rendered("review")
    _in_order(
        text,
        "worktree add --no-checkout --detach",
        "sparse-checkout set --cone",
        "reset --hard",
        "git show <state>:<path>",
    )


def test_the_codegraph_guide_and_readme_name_sparse() -> None:
    guide = files("taskmanager").joinpath("guides/codegraph.md").read_text(encoding="utf-8")
    assert "sparse worktree" in guide
    assert "indexes the cone only" in guide
    readme = README.read_text(encoding="utf-8")
    assert re.search(
        r"git 2\.37 or later for a repository that sets `repos\.<repo>\.sparse`", readme
    )
