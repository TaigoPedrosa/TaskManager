"""No guide calls the merge step landing, and the merge guide is Resolving a stopped merge.

Each guide is read as an agent reads it, through `tm guide <topic>`.
"""

import re
from pathlib import Path

import pytest
from test_guides import _topics
from typer.testing import CliRunner

from taskmanager.cli.main import app

STEM = re.compile(r"\bland\w*", re.IGNORECASE)
# The wording ledger rows and git merge subjects written before the rename keep.
HISTORY = ("job land", "(land [^ ]+ on|", "land <branch> on <target>")


def rendered(topic: str, where: Path) -> str:
    result = CliRunner().invoke(app, ["guide", topic, "--builtin", "-C", str(where)])
    assert result.exit_code == 0, result.output
    return result.output


def land_words(text: str) -> list[str]:
    for form in HISTORY:
        text = text.replace(form, "")
    return STEM.findall(text)


def section(text: str, heading: str) -> str:
    parts = re.split(r"^## ", text, flags=re.MULTILINE)
    return next(p for p in parts if p.startswith(heading))


def test_a_text_with_a_land_word_outside_a_history_form_is_found() -> None:
    assert land_words("a landing job") == ["landing"]
    assert land_words("grep `job land` and `(land [^ ]+ on|merge`") == []


@pytest.mark.parametrize("topic", _topics())
def test_no_guide_has_a_word_of_the_stem_land(topic: str, tmp_path: Path) -> None:
    assert land_words(rendered(topic, tmp_path)) == []


def test_the_merge_guide_is_titled_resolving_a_stopped_merge(tmp_path: Path) -> None:
    assert rendered("merge", tmp_path).startswith("# Resolving a stopped merge\n")


def test_the_conflict_stop_is_in_the_sync_section_and_target_moved_in_the_merge_job_section(
    tmp_path: Path,
) -> None:
    text = rendered("merge", tmp_path)
    sync = section(text, "A stopped sync")
    job = section(text, "A stopped merge job")
    assert "- `conflict`: " in sync
    assert "- `target moved`: " in job
    assert "- `conflict`: " not in job
    assert "- `target moved`: " not in sync


@pytest.mark.parametrize(
    "topic", ["overview", "dispatch", "plan", "review", "fix", "implement", "intake", "investigate"]
)
def test_a_guide_shows_section_verbs_with_the_key_as_its_own_argument(
    topic: str, tmp_path: Path
) -> None:
    assert not re.search(r"tm section (get|set|append) \S+:\S", rendered(topic, tmp_path))
