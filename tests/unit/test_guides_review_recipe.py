"""`tm guide review` carries the defect recipe a reviewer on any harness follows."""

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app


@pytest.fixture(scope="module")
def guide(tmp_path_factory: pytest.TempPathFactory) -> str:
    # An empty root: without one, tm finds the estate of the checkout the suite runs in.
    root = tmp_path_factory.mktemp("no-estate")
    result = CliRunner().invoke(app, ["guide", "review", "-C", str(root)])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


@pytest.mark.parametrize(
    "line",
    [
        "Read every hunk line by line, then the function around it, and for every line ask what input, state, timing or ordering makes it wrong. Then for each change ask:",
        "**Removed**: what did each deleted or replaced line enforce (a guard, an error path, a validation, a test case), and where does the new code enforce it?",
        "**Pitfalls**: the known traps of this language, framework and datastore: a paged query sorted on a non-unique key, falsy zero, a mutable default, timezone drift, float equality.",
        "With the list made, read the range once more for what is not on it.",
    ],
)
def test_the_review_recipe_carries_the_line(guide: str, line: str) -> None:
    assert line in guide


def test_the_recipe_no_longer_defers_to_a_review_skill(guide: str) -> None:
    section = guide.split("## 3. Review the range")[1].split("## Waiting")[0]
    assert "code-review" not in section
    assert "this recipe applies" not in section
