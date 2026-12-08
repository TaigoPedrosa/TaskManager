"""A citation of a guide section names a section that guide has.

The texts are the guides, the skills with their references, the commands and the tm-wave
workflow. A section renumbered in one guide leaves every citation of its old number pointing at
the wrong passage, so the citation is checked against the headings.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GUIDES = REPO / "src/taskmanager/guides"
TEXTS = [
    *sorted(GUIDES.glob("*.md")),
    *sorted((REPO / "plugin/skills").rglob("*.md")),
    *sorted((REPO / "plugin/commands").glob("*.md")),
    REPO / "plugin/workflows/tm-wave.js",
]

_SECTION = re.compile(r"^## (\d+)\.", re.MULTILINE)
_CITATION = re.compile(r"`tm guide ([a-z][a-z-]*)`,?\s+§(\d+)")


def sections(guide_text: str) -> set[int]:
    return {int(n) for n in _SECTION.findall(guide_text)}


def broken_citations(text: str, guides: dict[str, str]) -> list[tuple[str, int, list[int]]]:
    """Each citation in `text` whose section its guide lacks: guide, number, the numbers it has."""
    broken = []
    for guide, number in _CITATION.findall(text):
        have = sections(guides.get(guide, ""))
        if int(number) not in have:
            broken.append((guide, int(number), sorted(have)))
    return broken


def test_a_citation_of_a_missing_section_is_found() -> None:
    guides = {"fix": "## 1. A\n\n## 2. B\n\n## Never\n"}
    assert broken_citations("See `tm guide fix` §3.", guides) == [("fix", 3, [1, 2])]


def test_a_citation_of_an_existing_section_passes_with_or_without_a_comma() -> None:
    guides = {"fix": "## 1. A\n\n## 2. B\n"}
    assert broken_citations("See `tm guide fix` §2 and `tm guide fix`, §1.", guides) == []


def test_a_citation_with_a_comma_before_the_section_sign_is_checked() -> None:
    assert broken_citations("See `tm guide fix`, §9.", {"fix": "## 1. A\n"}) == [("fix", 9, [1])]


def test_a_citation_of_a_guide_that_does_not_exist_is_found() -> None:
    assert broken_citations("See `tm guide nope` §1.", {}) == [("nope", 1, [])]


def test_an_unnumbered_heading_is_not_a_section() -> None:
    guides = {"fix": "## 1. A\n\n## Never\n"}
    assert broken_citations("`tm guide fix` §2", guides) == [("fix", 2, [1])]


def test_every_citation_in_the_texts_names_a_section_its_guide_has() -> None:
    guides = {p.stem: p.read_text(encoding="utf-8") for p in sorted(GUIDES.glob("*.md"))}
    failures = [
        f"{path.relative_to(REPO)}: `tm guide {guide}` §{number}; the guide has sections {have}"
        for path in TEXTS
        for guide, number, have in broken_citations(path.read_text(encoding="utf-8"), guides)
    ]
    assert not failures, "\n".join(failures)
