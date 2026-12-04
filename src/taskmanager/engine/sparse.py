"""The directories a sparse repository's worktrees check out, filled from a node's frontmatter."""

import itertools
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

_PLACEHOLDER: Final = re.compile(r"\{([A-Za-z_][A-Za-z0-9_-]*)\}")
_SEGMENT: Final = re.compile(r"[A-Za-z0-9._-]*")
# A value fills part of one segment, so it holds no `/` and nothing git or tm-wave reads specially.
_VALUE: Final = re.compile(r"[A-Za-z0-9._-]+")


class SparseValueError(ValueError):
    def __init__(self, node_id: str, key: str, value: Any) -> None:
        super().__init__(f"sparse: {node_id}'s {key} = {value!r} is not one directory name")


def check_directory(entry: str) -> str:
    """`entry` when it is a cone directory relative to the repository root, a `{key}` placeholder
    allowed inside a segment; a ValueError naming the rule it breaks otherwise."""

    def refuse(rule: str) -> ValueError:
        return ValueError(f"'{entry}' is not a cone directory: {rule}")

    if not entry:
        raise refuse("it is empty")
    for segment in entry.split("/"):
        if not segment:
            raise refuse("it starts or ends with '/' or holds an empty segment")
        if segment in (".", ".."):
            raise refuse("a segment is '.' or '..'")
        if not _SEGMENT.fullmatch(_PLACEHOLDER.sub("", segment)):
            raise refuse(
                "a segment holds a character outside letters, digits, '.', '_', '-' and "
                "'{key}' placeholders"
            )
    return entry


def _values(node_id: str, key: str, value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    out: list[str] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise SparseValueError(node_id, key, value)
        text = str(item)
        if not _VALUE.fullmatch(text) or text in (".", ".."):
            raise SparseValueError(node_id, key, value)
        out.append(text)
    if not out:
        raise SparseValueError(node_id, key, value)
    return out


def fill(
    directories: Sequence[str], chain: Sequence[tuple[str, Mapping[str, Any]]]
) -> tuple[str, ...]:
    """The cone directories, each `{key}` taking the value of `key` from the nearest node of
    `chain` that holds it. A key no node holds, or one holding null, drops its entry."""
    filled: dict[str, None] = {}
    for entry in directories:
        keys = list(dict.fromkeys(_PLACEHOLDER.findall(entry)))
        values: list[list[str]] = []
        for key in keys:
            holder = next(((nid, fm) for nid, fm in chain if key in fm), None)
            if holder is None or holder[1][key] is None:
                break
            values.append(_values(holder[0], key, holder[1][key]))
        else:
            for combo in itertools.product(*values):
                text = entry
                for key, value in zip(keys, combo, strict=True):
                    text = text.replace(f"{{{key}}}", value)
                filled[text] = None
    return tuple(filled)
