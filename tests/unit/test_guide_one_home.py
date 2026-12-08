"""A sentence of twelve words or more is written in one of the texts, never in two.

The texts are the guides, the skills with their references, the commands and the strings of the
tm-wave workflow. A fact stated twice drifts, so the second place points at the guide of the role
that acts on it.
"""

import re
from collections import defaultdict
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MARKDOWN = [
    *sorted((REPO / "src/taskmanager/guides").glob("*.md")),
    *sorted((REPO / "plugin/skills").rglob("*.md")),
    *sorted((REPO / "plugin/commands").glob("*.md")),
]
WORKFLOW = REPO / "plugin/workflows/tm-wave.js"
MIN_WORDS = 12

_FENCE = re.compile(r"^(```|~~~).*?^\1[ \t]*$", re.MULTILINE | re.DOTALL)
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
_TOKEN = re.compile(r"\{\{\s*([^}\s]+)\s*\}\}")
_BOUNDARY = re.compile(r"(?<=[.!?:;])\s+|\n\s*\n|\n\s*(?:[-*]|\d+\.)\s+|\n\s*\|")
_JS_STRING = re.compile(
    r"'((?:[^'\\\n]|\\.)*)'|\"((?:[^\"\\\n]|\\.)*)\"|`((?:[^`\\]|\\.)*)`", re.DOTALL
)


def _normalise(sentence: str) -> str:
    folded = re.sub(r"[^\w\s]", " ", sentence.replace("`", "").lower())
    return " ".join(folded.split())


def sentences(text: str) -> list[str]:
    """Each sentence of a prose text, normalised; fenced code blocks are skipped."""
    prose = _FENCE.sub("", _FRONTMATTER.sub("", text))
    prose = _TOKEN.sub(lambda m: m.group(1), prose)
    return [s for part in _BOUNDARY.split(prose) if (s := _normalise(part))]


def workflow_strings(source: str) -> str:
    return "\n\n".join(
        next(g for g in m.groups() if g is not None) for m in _JS_STRING.finditer(source)
    )


def long_sentences(text: str) -> set[str]:
    return {s for s in sentences(text) if len(s.split()) >= MIN_WORDS}


def shared_sentences(texts: dict[str, str]) -> dict[str, list[str]]:
    """Each long sentence found in two or more texts, with the names of those texts."""
    homes: dict[str, list[str]] = defaultdict(list)
    for name, text in texts.items():
        for sentence in long_sentences(text):
            homes[sentence].append(name)
    return {s: names for s, names in homes.items() if len(names) > 1}


def _texts() -> dict[str, str]:
    texts = {str(p.relative_to(REPO)): p.read_text(encoding="utf-8") for p in MARKDOWN}
    texts[str(WORKFLOW.relative_to(REPO))] = workflow_strings(WORKFLOW.read_text(encoding="utf-8"))
    return texts


ELEVEN = "one two three four five six seven eight nine ten eleven"


def test_a_sentence_of_twelve_words_in_two_texts_is_found_and_one_of_eleven_is_not() -> None:
    twelve = f"{ELEVEN} twelve."
    found = shared_sentences({"a.md": f"Intro here. {twelve}", "b.md": f"{twelve} Other."})
    assert list(found.values()) == [["a.md", "b.md"]]
    assert shared_sentences({"a.md": f"{ELEVEN}.", "b.md": f"{ELEVEN}."}) == {}


def test_case_punctuation_backticks_and_tokens_do_not_hide_a_copy() -> None:
    a = f"Run `{ELEVEN}` at {{{{lease_ttl.fix}}}} seconds."
    b = f"RUN {ELEVEN}, at lease_ttl.fix seconds!"
    assert len(shared_sentences({"a.md": a, "b.md": b})) == 1


def test_a_sentence_repeated_within_one_text_and_a_fenced_block_are_not_copies() -> None:
    twelve = f"{ELEVEN} twelve."
    assert shared_sentences({"a.md": f"{twelve} {twelve}", "b.md": "Other."}) == {}
    assert shared_sentences({"a.md": f"```\n{twelve}\n```", "b.md": twelve}) == {}


def test_no_sentence_of_twelve_words_or_more_is_written_in_two_texts() -> None:
    shared = shared_sentences(_texts())
    assert not shared, "\n".join(
        f"{' and '.join(names)}: {sentence}" for sentence, names in sorted(shared.items())
    )


@pytest.mark.parametrize("path", [*MARKDOWN, WORKFLOW], ids=lambda p: str(p.relative_to(REPO)))
def test_every_text_is_read(path: Path) -> None:
    assert path.is_file()
