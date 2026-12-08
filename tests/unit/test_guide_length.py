"""A guide stays under the word count recorded for it.

A guide is read whole at the start of a step, so growth costs every run. A ceiling is raised
only in a reviewed change that says what the guide gained.
"""

from pathlib import Path

import pytest

GUIDES = Path(__file__).resolve().parents[2] / "src/taskmanager/guides"

CEILINGS = {
    "codegraph": 960,
    "dispatch": 3400,
    "fix": 1350,
    "implement": 1950,
    "intake": 900,
    "investigate": 800,
    "merge": 2400,
    "overview": 6400,
    "plan": 4950,
    "review": 2300,
}


def over_ceiling(name: str, text: str, ceilings: dict[str, int]) -> str | None:
    """The failure message for a guide over its ceiling or without one, else None."""
    words = len(text.split())
    if name not in ceilings:
        return f"{name}: {words} words and no recorded ceiling"
    if words > ceilings[name]:
        return f"{name}: {words} words, over its ceiling of {ceilings[name]}"
    return None


def test_a_guide_over_its_ceiling_fails_and_one_at_it_passes() -> None:
    assert over_ceiling("g", "a b c", {"g": 2}) == "g: 3 words, over its ceiling of 2"
    assert over_ceiling("g", "a b", {"g": 2}) is None


def test_a_guide_without_a_ceiling_fails() -> None:
    assert over_ceiling("g", "a b", {}) == "g: 2 words and no recorded ceiling"


@pytest.mark.parametrize("path", sorted(GUIDES.glob("*.md")), ids=lambda p: p.stem)
def test_each_guide_stays_under_its_ceiling(path: Path) -> None:
    assert (
        message := over_ceiling(path.stem, path.read_text(encoding="utf-8"), CEILINGS)
    ) is None, message


def test_no_ceiling_names_a_guide_that_is_gone() -> None:
    assert set(CEILINGS) <= {p.stem for p in GUIDES.glob("*.md")}
