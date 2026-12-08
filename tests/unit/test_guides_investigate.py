"""Every command the investigate guide names exists."""

from importlib.resources import files

import pytest
from test_guides import _assert_command_exists, _tm_commands
from typer.testing import CliRunner

from taskmanager.cli.main import app


def _guide_file(topic: str) -> str:
    return str(files("taskmanager").joinpath(f"guides/{topic}.md").read_text(encoding="utf-8"))


@pytest.mark.parametrize("command", _tm_commands(_guide_file("investigate")))
def test_every_command_the_investigate_guide_names_is_real(command: str) -> None:
    _assert_command_exists("investigate.md", command)
    tokens = command.split()
    words = [t for t in tokens[1:] if not t.startswith(("-", "<", '"'))][:2]
    result = CliRunner().invoke(app, [*words, "--help"])
    assert result.exit_code == 0, f"{command}: {result.output}"
