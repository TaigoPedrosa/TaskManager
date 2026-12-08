"""`docs/web-protocol.md` names every body part and event type the web server sends, and none it
no longer sends."""

import re
from pathlib import Path

from taskmanager.web.bodies import _BODY_PARTS
from taskmanager.web.events import EventType

DOC = Path(__file__).resolve().parents[2] / "docs/web-protocol.md"

# `sections` travels as its own op, so it is not in the parts a body diff replaces whole.
SENT_PARTS = {*_BODY_PARTS, "sections"}
SENT_TYPES = {t.value for t in EventType}


def listed(text: str, heading: str) -> set[str]:
    """The names a section lists as `- \\`name\\`:` bullets."""
    section = re.search(rf"^## {heading}\n(.*?)(?=^## )", text, re.DOTALL | re.MULTILINE)
    assert section is not None, f"no section {heading}"
    return set(re.findall(r"^- `([a-z_]+)`:", section.group(1), re.MULTILINE))


def test_the_doc_lists_exactly_the_body_parts_the_server_sends() -> None:
    assert listed(DOC.read_text(), "Bodies") == SENT_PARTS


def test_the_doc_lists_exactly_the_event_types_the_server_emits() -> None:
    assert listed(DOC.read_text(), "Events") == SENT_TYPES


def test_the_checker_reads_a_missing_and_an_extra_name() -> None:
    text = "## Bodies\n- `node`: a\n- `checks`: b\n\n## Next\n"
    assert listed(text, "Bodies") == {"node", "checks"}
    assert listed(text, "Bodies") != SENT_PARTS
