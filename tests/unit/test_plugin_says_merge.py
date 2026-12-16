import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugin"

READERS = (
    *sorted((PLUGIN / "commands").glob("*.md")),
    *sorted((PLUGIN / "skills").glob("*/SKILL.md")),
    *sorted((PLUGIN / "skills").glob("*/references/*.md")),
    ROOT / "README.md",
)

LAND_WORD = re.compile(
    r"\b(land|lands|landing|landings|landed|LANDED|COMPLETED|land_on|land_order|after_land)\b"
    r"|tm land\b",
    re.IGNORECASE,
)


def _release_section(version: str) -> str:
    text = (ROOT / "CHANGELOG.md").read_text()
    match = re.search(
        rf"^## \[{re.escape(version)}\].*?(?=^## \[|\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match, f"CHANGELOG.md has no {version} section"
    return match.group(0)


def test_the_readers_are_found():
    assert len(READERS) > 10


@pytest.mark.parametrize("path", READERS, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_command_skill_or_readme_passage_says_land(path):
    found = [
        f"{n}: {line.strip()[:100]}"
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if LAND_WORD.search(line)
    ]
    assert not found, found


def test_the_changelog_names_the_owed_review_decision():
    assert "decision-owed-review-" in _release_section("0.3.31")
