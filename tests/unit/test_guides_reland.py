import re

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app

GUIDES = ("fix", "overview", "plan", "merge")


def sentences(topic: str) -> list[str]:
    result = CliRunner().invoke(app, ["guide", topic])
    assert result.exit_code == 0, result.output
    return re.split(r"(?<=[.;:])\s+(?=[A-Z`])", " ".join(result.output.split()))


@pytest.mark.parametrize("topic", GUIDES)
def test_the_guides_say_a_landed_containers_fix_continues_its_own_branch(topic: str) -> None:
    said = sentences(topic)

    assert any("fix continues its own branch with its target merged in" in s for s in said), topic
    retiring = [
        s
        for s in said
        if re.search(r"\bfix", s) and re.search(r"\bset(s it)? aside as `tm/|retire", s)
    ]
    assert retiring == [], topic
    assert [s for s in said if "backup" in s and "web detail" in s] == [], topic


def test_the_overview_and_the_reopen_help_say_a_completed_container_reopens_on_its_own_branch() -> (
    None
):
    overview = " ".join(sentences("overview"))

    assert (
        "A `COMPLETED` spec or plan reopens too, to take new children: it goes back to `READY` on "
        "its own branch with its target merged in" in overview
    )
    assert (
        "once the new ones have; `--new-branch` sets the old one aside as `tm/<container-id>@<n>` "
        "instead." in overview
    )
    assert "on a new branch" not in overview
    help_text = CliRunner().invoke(app, ["task", "reopen", "--help"])
    assert help_text.exit_code == 0, help_text.output
    assert (
        "a COMPLETED spec or plan back to READY for new children, on its own branch, the target "
        "merged in." in " ".join(help_text.output.split())
    )
