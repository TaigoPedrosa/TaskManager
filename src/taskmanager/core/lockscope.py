"""The lock-key contract: what a key names, which modes a task declares, when two keys conflict and
which branch a step's edits land on. Pure: it reads neither the disk nor the database."""

import ast
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from taskmanager.core.enums import LockType, VerificationType
from taskmanager.core.status import Action
from taskmanager.engine.chains import Tree, landing_target

KeyKind = Literal["file", "symbol", "pseudo", "heading"]

IMPORTS = "<imports>"
MODULE = "<module>"
PREAMBLE = "<preamble>"

_PYTHON = (".py", ".pyi")
_MARKDOWN = (".md", ".markdown")
_PYTHON_PSEUDO_SCOPES = (IMPORTS, MODULE)
_CLOSING_HASHES = re.compile(r"(?:^|\s+)#+\s*$")
_INDEXED = re.compile(r"^(.*)\[(\d+)\]$", re.DOTALL)
_PATHY_VERIFICATIONS = frozenset(
    {VerificationType.FILE_EXISTS, VerificationType.FILE_ABSENT, VerificationType.FILE_CONTAINS}
)

ACCEPTED_FORMS = (
    "<path>, <path>::<Name>(.<Name>)*, <path>::<imports>, <path>::<module> (Python files), "
    "<path>#<Heading>(#<Heading>)*, <path>#<Heading>[k], <path>#<preamble> (Markdown files); "
    "write # in a heading as \\# and a backslash there as \\\\"
)


class LockKeyError(ValueError):
    """A lock key or a declared list the contract refuses."""


@dataclass(frozen=True)
class ScopeKey:
    """One lock key. A heading element keeps its `[k]` suffix when the key wrote one."""

    path: str
    kind: KeyKind
    scope: tuple[str, ...]

    def __str__(self) -> str:
        path = self.path
        if self.kind == "file":
            return path
        if self.kind == "symbol":
            return f"{path}::{'.'.join(self.scope)}"
        if self.kind == "pseudo" and self.path.endswith(_PYTHON):
            return f"{path}::{self.scope[0]}"
        return path + "".join(f"#{_escape(element)}" for element in self.scope)


@dataclass(frozen=True)
class LockKey:
    key: ScopeKey
    mode: LockType


WaitKind = Literal["hold", "edge", "chain", "children"]


@dataclass(frozen=True)
class Wait:
    """One wait of a node on `holder`, the node whose landing ends it. A `hold` is a file hold on
    `key`; an `edge` an unsatisfied dependency, a `chain` a migration writer ahead of it and
    `children` a container's unfinished child."""

    holder: str
    kind: WaitKind
    key: str = ""


@dataclass(frozen=True)
class Release:
    """The hold of `waiter` on `holder`'s `key` that `released_holds` lets go, and the wait cycle
    it closed: each id followed by the node it waits on, the first repeated at the end."""

    waiter: str
    holder: str
    key: str
    cycle: tuple[str, ...]


@dataclass(frozen=True)
class Holder:
    task_id: str
    key: LockKey
    mode: LockType


class Verification(Protocol):
    @property
    def verification_type(self) -> VerificationType: ...
    @property
    def target_path(self) -> str | None: ...


class DomainTree(Tree, Protocol):
    def children(self, node_id: str) -> list[str]: ...


def _refuse(text: str, why: str) -> LockKeyError:
    return LockKeyError(f"lock key {text!r} is refused: {why}; tm accepts {ACCEPTED_FORMS}")


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("#", "\\#")


def _split_unescaped(text: str, whole: str) -> list[str]:
    """`text` cut at each unescaped `#`, with `\\#` and `\\\\` resolved in every piece."""
    pieces = [""]
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            nxt = text[i + 1 : i + 2]
            if nxt not in ("#", "\\"):
                raise _refuse(whole, "a backslash escapes only # or a backslash")
            pieces[-1] += nxt
            i += 2
            continue
        if char == "#":
            pieces.append("")
        else:
            pieces[-1] += char
        i += 1
    return pieces


def _split_at(text: str, opens: Callable[[str, int], bool]) -> tuple[str, str | None]:
    """The path before the first place `opens` says a scope starts, and the text after it."""
    for i in range(len(text)):
        if opens(text[:i], i):
            return text[:i], text[i:]
    return text, None


def _python_split(text: str) -> tuple[str, str | None]:
    """The path and the symbol text after the first `::` that follows a Python path."""
    path, rest = _split_at(
        text, lambda head, i: text.startswith("::", i) and head.endswith(_PYTHON)
    )
    return path, None if rest is None else rest[2:]


def _markdown_split(text: str) -> tuple[str, str | None]:
    """The path and the heading text after the first `#` that follows a Markdown path; a `#` in
    any other path is part of its name."""
    path, rest = _split_at(text, lambda head, i: text[i] == "#" and head.endswith(_MARKDOWN))
    return path, None if rest is None else rest[1:]


def _check_path(path: str, text: str) -> None:
    if not path:
        raise _refuse(text, "the path is empty")
    if path.startswith("/"):
        raise _refuse(text, "the path is absolute")
    for segment in path.split("/"):
        if segment in ("", ".", ".."):
            raise _refuse(text, f"the path holds an empty, '.' or '..' segment ({segment!r})")


def _heading(element: str, text: str) -> str:
    stripped = element.strip()
    stripped = _CLOSING_HASHES.sub("", stripped).strip()
    indexed = _INDEXED.match(stripped)
    base, suffix = (
        (indexed.group(1).rstrip(), f"[{indexed.group(2)}]") if indexed else (stripped, "")
    )
    if not base:
        raise _refuse(text, "a heading name is empty")
    if suffix and int(suffix[1:-1]) < 1:
        raise _refuse(text, "a heading index starts at 1")
    return base + suffix


def heading_index(element: str) -> tuple[str, int | None]:
    """A heading element split into its text and its 1-based `[k]` index, `None` when bare."""
    indexed = _INDEXED.match(element)
    if indexed:
        return indexed.group(1), int(indexed.group(2))
    return element, None


def parse_key(text: str) -> ScopeKey:
    if not isinstance(text, str) or not text:
        raise _refuse(str(text), "the key is empty")
    path, symbol = _python_split(text)
    if symbol is not None:
        return _parse_python(text, path, symbol)
    path, tail = _markdown_split(text)
    if tail is None:
        # A directory may be written with its trailing `/`; it names the same key without it.
        path = path.removesuffix("/")
    _check_path(path, text)
    if "::" in path and not path.endswith(_PYTHON):
        raise _refuse(text, "'::' is valid only after a .py or .pyi path")
    if tail is None:
        return ScopeKey(path, "file", ())
    headings = _split_unescaped(tail, text)
    if headings == [PREAMBLE]:
        return ScopeKey(path, "pseudo", (PREAMBLE,))
    if len(headings) == 1 and re.fullmatch(r"<[^<>]*>", headings[0].strip()):
        raise _refuse(text, f"{headings[0].strip()!r} is not a known pseudo-scope")
    return ScopeKey(path, "heading", tuple(_heading(h, text) for h in headings))


def _parse_python(text: str, path: str, symbol: str) -> ScopeKey:
    _check_path(path, text)
    if not symbol:
        raise _refuse(text, "the symbol is empty")
    if symbol.startswith("<"):
        if symbol not in _PYTHON_PSEUDO_SCOPES:
            raise _refuse(text, f"{symbol!r} is not a known pseudo-scope")
        return ScopeKey(path, "pseudo", (symbol,))
    names = tuple(symbol.split("."))
    if not all(name.isidentifier() for name in names):
        raise _refuse(text, "a symbol is a dotted run of Python names")
    return ScopeKey(path, "symbol", names)


def file_key(path: str) -> ScopeKey:
    """A verification's path as a whole-file key: a `#` or `::` in it is part of its name."""
    whole = path.removesuffix("/")
    _check_path(whole, path)
    return ScopeKey(whole, "file", ())


def _list_of_keys(
    frontmatter: Mapping[str, Any], name: str, mode: LockType, strict: bool
) -> list[LockKey]:
    value = frontmatter.get(name)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        if not strict:
            return []
        raise LockKeyError(
            f"{name} is a YAML list of lock key strings, got {value!r}; tm accepts {ACCEPTED_FORMS}"
        )
    keys: dict[LockKey, None] = {}
    for item in value:
        try:
            keys[LockKey(parse_key(item), mode)] = None
        except LockKeyError:
            if strict:
                raise
    return list(keys)


def declared_keys(
    frontmatter: Mapping[str, Any], verifications: Iterable[Verification], strict: bool = True
) -> list[LockKey]:
    """The keys a node declares. `strict` raises `LockKeyError` for a key the grammar refuses;
    a reader of other nodes' data passes `strict=False` and skips it, so one bad key stops only
    the claim and the import that check it."""
    if "files" in frontmatter and strict:
        raise LockKeyError(
            f"the files key is refused; list lock keys under declared_files or shared_files; "
            f"tm accepts {ACCEPTED_FORMS}"
        )
    exclusive = _list_of_keys(frontmatter, "declared_files", LockType.EXCLUSIVE, strict)
    shared = _list_of_keys(frontmatter, "shared_files", LockType.SHARED, strict)
    exclusive_scopes = {k.key for k in exclusive}
    whole_exclusive = {k.key.path for k in exclusive if k.key.kind == "file"}
    for k in shared:
        if not strict:
            break
        if k.key in exclusive_scopes:
            raise LockKeyError(
                f"{k.key} is in both declared_files and shared_files: list it in one of them"
            )
        if k.key.path in whole_exclusive:
            raise LockKeyError(
                f"{k.key} is shared while {k.key.path} is declared whole and exclusive: drop the "
                "shared key, which the whole file already covers"
            )
    keys = [*exclusive, *shared]
    named = {k.key.path for k in keys}
    for v in verifications:
        if v.verification_type in _PATHY_VERIFICATIONS and v.target_path:
            try:
                key = file_key(v.target_path)
            except LockKeyError:
                if strict:
                    raise
                continue
            if key.path not in named:
                named.add(key.path)
                keys.append(LockKey(key, LockType.EXCLUSIVE))
    return keys


def declared_paths(keys: Iterable[LockKey]) -> list[str]:
    return list(dict.fromkeys(k.key.path for k in keys))


def union_keys(keys: Iterable[LockKey]) -> list[LockKey]:
    held: dict[ScopeKey, LockType] = {}
    for k in keys:
        if held.get(k.key) != LockType.EXCLUSIVE:
            held[k.key] = k.mode
    return [LockKey(key, mode) for key, mode in held.items()]


def canonical_element(element: str) -> str:
    # `Text[1]` and the bare `Text` name one heading: a bare key with duplicates is refused at
    # claim, so a held bare key is the only one.
    text, index = heading_index(element)
    return text if index == 1 else element


def lock_relation(a: tuple[str, ...], b: tuple[str, ...]) -> Literal["same", "a", "b"] | None:
    """`a` or `b` when that scope is the other's ancestor, `same`, or `None` when disjoint."""
    shorter = min(len(a), len(b))
    if tuple(map(canonical_element, a[:shorter])) != tuple(map(canonical_element, b[:shorter])):
        return None
    if len(a) == len(b):
        return "same"
    return "a" if len(a) < len(b) else "b"


def _holds_below(directory: ScopeKey, path: str) -> bool:
    """Whether the whole-path key `directory` names a directory above `path`, at a `/` boundary
    only, so `tests/unit` never holds `tests/unit_helpers.py`."""
    return directory.kind == "file" and path.startswith(directory.path + "/")


def conflicts(a: LockKey, b: LockKey) -> bool:
    """The matrix, with a directory key the ancestor of every key under it."""
    if a.key.path != b.key.path:
        if _holds_below(a.key, b.key.path):
            return a.mode == LockType.EXCLUSIVE
        if _holds_below(b.key, a.key.path):
            return b.mode == LockType.EXCLUSIVE
        return False
    relation = lock_relation(a.key.scope, b.key.scope)
    if relation is None:
        return False
    if relation == "same":
        return LockType.EXCLUSIVE in (a.mode, b.mode)
    ancestor = a if relation == "a" else b
    return ancestor.mode == LockType.EXCLUSIVE


def lock_domain(t: DomainTree, node_id: str, action: Action) -> str:
    if action == Action.FIX and t.children(node_id):
        return node_id
    if action in (Action.IMPLEMENT, Action.FIX):
        return landing_target(t, node_id)
    raise ValueError(f"a {action} step holds no lock domain")


def _path_between(graph: Mapping[str, Sequence[str]], start: str, goal: str) -> list[str] | None:
    came: dict[str, str | None] = {start: None}
    frontier = [start]
    while frontier:
        following: list[str] = []
        for current in frontier:
            if current == goal:
                path = [current]
                while (previous := came[path[-1]]) is not None:
                    path.append(previous)
                return path[::-1]
            for succ in graph.get(current, ()):
                if succ not in came:
                    came[succ] = current
                    following.append(succ)
        frontier = following
    return None


def _has_cycle(graph: Mapping[str, Sequence[str]]) -> bool:
    done: set[str] = set()

    def visit(node: str, path: set[str]) -> bool:
        if node in path:
            return True
        if node in done:
            return False
        path.add(node)
        found = any(visit(succ, path) for succ in graph.get(node, ()))
        path.discard(node)
        done.add(node)
        return found

    return any(visit(node, set()) for node in graph)


def released_holds(
    knots: Sequence[frozenset[str]], waits: Mapping[str, Sequence[Wait]], order: Sequence[str]
) -> list[Release]:
    """For each knot with a file hold on a cycle, the one hold to let go: the hold whose waiter
    comes first in `order`, discovery's offer order. Only a hold that is its waiter's sole wait on
    that holder can go, since another wait on the same node would keep the cycle closed. A hold
    goes only when the knot has no cycle left without it; a knot that stays a knot keeps every
    hold and is escalated."""
    rank = {node: i for i, node in enumerate(order)}
    released: list[Release] = []
    for knot in sorted(knots, key=min):
        inside = {
            node: sorted({w.holder for w in waits.get(node, ()) if w.holder in knot})
            for node in sorted(knot)
        }
        holds = [
            (rank.get(node, len(rank)), node, w.holder, w.key)
            for node in sorted(knot)
            for w in waits.get(node, ())
            if w.kind == "hold"
            and w.holder in knot
            and all(o.kind == "hold" for o in waits.get(node, ()) if o.holder == w.holder)
        ]
        for _, waiter, holder, key in sorted(holds):
            back = _path_between(inside, holder, waiter)
            without = {
                node: [h for h in on if (node, h) != (waiter, holder)]
                for node, on in inside.items()
            }
            if back is not None and not _has_cycle(without):
                released.append(Release(waiter, holder, key, (waiter, *back)))
                break
    return released


Scope = tuple[str, ...]
Range = tuple[int, int]

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Span:
    """The lines a scope owns, 1-based and inclusive. `first` and `last` bound the scope; `ranges`
    are the exact runs inside them, which differ when same-named definitions sit apart."""

    scope: Scope
    first: int
    last: int
    ranges: tuple[Range, ...] = field(default=(), compare=False)

    def lines(self) -> Iterable[int]:
        for first, last in self.ranges or ((self.first, self.last),):
            yield from range(first, last + 1)


@dataclass(frozen=True)
class Refusal:
    """A run of changed lines no exclusive key allows. `side` says whether the lines are read in
    the base text (`old`) or the tip text (`new`); `parse_error` is set when a Python side does
    not parse, with `first` and `last` zero."""

    path: str
    first: int
    last: int
    scope: Scope
    side: Literal["old", "new"] = "new"
    parse_error: str | None = None

    @property
    def key(self) -> str:
        if not self.scope:
            return self.path
        if self.path.endswith(_MARKDOWN):
            kind: KeyKind = "pseudo" if self.scope == (PREAMBLE,) else "heading"
        else:
            kind = "pseudo" if self.scope[0].startswith("<") else "symbol"
        return str(ScopeKey(self.path, kind, self.scope))


def _lines(text: str) -> list[str]:
    # Git counts lines by "\n" alone, which `str.splitlines` does not.
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _attached_first(first: int, lines: list[str]) -> int:
    i = first - 1
    while i >= 1 and (not lines[i - 1].strip() or lines[i - 1].lstrip().startswith("#")):
        i -= 1
    return i + 1


def _assigned_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple | ast.List):
        return [name for element in target.elts for name in _assigned_names(element)]
    if isinstance(target, ast.Starred):
        return _assigned_names(target.value)
    return []


def _defined_names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.Assign):
        return [name for target in node.targets for name in _assigned_names(target)]
    if isinstance(node, ast.AnnAssign | ast.AugAssign):
        return _assigned_names(node.target)
    return []


def _holds_only_imports(node: ast.stmt) -> bool:
    if isinstance(node, ast.Import | ast.ImportFrom):
        return True
    if isinstance(node, ast.If):
        bodies = [node.body, node.orelse]
    elif isinstance(node, ast.Try | ast.TryStar):
        bodies = [node.body, node.orelse, node.finalbody, *(h.body for h in node.handlers)]
    else:
        return False
    return all(_holds_only_imports(child) for body in bodies for child in body) and bool(node.body)


def _runs(lines: Iterable[int]) -> tuple[Range, ...]:
    runs: list[Range] = []
    for line in sorted(set(lines)):
        if runs and runs[-1][1] == line - 1:
            runs[-1] = (runs[-1][0], line)
        else:
            runs.append((line, line))
    return tuple(runs)


def _span(scope: Scope, ranges: Iterable[Range]) -> Span:
    runs = _runs(line for first, last in ranges for line in range(first, last + 1))
    return Span(scope, runs[0][0], runs[-1][1], runs)


def locate_python(text: str) -> list[Span]:
    """One span per symbol, plus `<imports>` and `<module>`; raises `SyntaxError` on a text that
    does not parse."""
    tree = ast.parse(text)
    lines = _lines(text)
    owned: dict[Scope, list[Range]] = {}

    def add(scope: Scope, first: int, last: int) -> None:
        owned.setdefault(scope, []).append((first, last))

    def symbols(body: list[ast.stmt], prefix: Scope) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                first = min([d.lineno for d in node.decorator_list] + [node.lineno])
                scope = (*prefix, node.name)
                add(scope, _attached_first(first, lines), node.end_lineno or node.lineno)
                if isinstance(node, ast.ClassDef):
                    symbols(node.body, scope)
                continue
            for name in _defined_names(node):
                add(
                    (*prefix, name),
                    _attached_first(node.lineno, lines),
                    node.end_lineno or node.lineno,
                )

    symbols(tree.body, ())
    for node in tree.body:
        if _holds_only_imports(node):
            add((IMPORTS,), node.lineno, node.end_lineno or node.lineno)

    taken = {
        line
        for ranges in owned.values()
        for first, last in ranges
        for line in range(first, last + 1)
    }
    spans = [_span(scope, ranges) for scope, ranges in owned.items()]
    rest = [line for line in range(1, len(lines) + 1) if line not in taken]
    if rest:
        spans.append(_span((MODULE,), _runs(rest)))
    return sorted(spans, key=lambda s: (s.first, len(s.scope)))


def locate_markdown(text: str) -> list[Span]:
    lines = _lines(text)
    headings: list[tuple[int, int, str]] = []
    fence: str | None = None
    for number, line in enumerate(lines, 1):
        opening = _FENCE.match(line)
        if fence is not None:
            closes = (
                opening
                and opening.group(1)[0] == fence[0]
                and len(opening.group(1)) >= len(fence)
                and not line.strip().strip(fence[0])
            )
            if closes:
                fence = None
            continue
        if opening:
            fence = opening.group(1)
            continue
        atx = _ATX.match(line)
        if atx:
            title = _CLOSING_HASHES.sub("", (atx.group(2) or "").strip()).strip()
            headings.append((number, len(atx.group(1)), title))

    parents: list[int | None] = []
    stack: list[int] = []
    for index, (_, level, _) in enumerate(headings):
        while stack and headings[stack[-1]][1] >= level:
            stack.pop()
        parents.append(stack[-1] if stack else None)
        stack.append(index)
    totals: dict[tuple[int | None, str], int] = {}
    for index, (_, _, title) in enumerate(headings):
        key = (parents[index], title)
        totals[key] = totals.get(key, 0) + 1
    seen: dict[tuple[int | None, str], int] = {}
    scopes: list[Scope] = []
    for index, (_, _, title) in enumerate(headings):
        key = (parents[index], title)
        seen[key] = seen.get(key, 0) + 1
        name = title if totals[key] == 1 else f"{title}[{seen[key]}]"
        parent_index = parents[index]
        parent = scopes[parent_index] if parent_index is not None else ()
        scopes.append((*parent, name))

    spans: list[Span] = []
    first_heading = headings[0][0] if headings else len(lines) + 1
    if first_heading > 1:
        spans.append(Span((PREAMBLE,), 1, first_heading - 1))
    for index, (number, level, _) in enumerate(headings):
        end = next((h[0] - 1 for h in headings[index + 1 :] if h[1] <= level), len(lines))
        spans.append(Span(scopes[index], number, end))
    return spans


@dataclass
class _FileDiff:
    old: str | None = None
    new: str | None = None
    hunks: list[tuple[int, int, int, int]] = field(default_factory=list)


def _diff_path(text: str, prefix: str) -> str | None:
    path = text.split("\t")[0].strip()
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith(prefix) else path


def _parse_diff(diff: str) -> list[_FileDiff]:
    files: list[_FileDiff] = []
    current: _FileDiff | None = None
    remaining = 0
    for line in diff.splitlines():
        if remaining > 0:
            if line[:1] in ("-", "+"):
                remaining -= 1
            continue
        if line.startswith("diff --git "):
            current = _FileDiff()
            files.append(current)
        elif line.startswith("--- "):
            if current is None or current.hunks or current.old is not None:
                current = _FileDiff()
                files.append(current)
            current.old = _diff_path(line[4:], "a/")
        elif line.startswith("+++ ") and current is not None:
            current.new = _diff_path(line[4:], "b/")
        elif current is not None and (match := _HUNK.match(line)):
            old_start, old_count, new_start, new_count = match.groups()
            hunk = (
                int(old_start),
                1 if old_count is None else int(old_count),
                int(new_start),
                1 if new_count is None else int(new_count),
            )
            current.hunks.append(hunk)
            remaining = hunk[1] + hunk[3]
    return files


def _canonical_scope(scope: Scope) -> Scope:
    return tuple(map(canonical_element, scope))


def _is_ancestor(ancestor: Scope, scope: Scope) -> bool:
    return len(ancestor) < len(scope) and _canonical_scope(ancestor) == _canonical_scope(
        scope[: len(ancestor)]
    )


class _Side:
    """One text of a file, its spans and, per line, the scopes that contain it."""

    def __init__(self, path: str, text: str | None) -> None:
        self.text = text or ""
        self.lines = _lines(self.text)
        self.parse_error: str | None = None
        self.spans: list[Span] = []
        if text and path.endswith(_PYTHON):
            try:
                self.spans = locate_python(text)
            except SyntaxError as error:
                self.parse_error = f"{error.msg} (line {error.lineno})"
        elif text and path.endswith(_MARKDOWN):
            self.spans = locate_markdown(text)
        self._by_line: dict[int, list[Scope]] = {}
        for span in self.spans:
            for line in span.lines():
                self._by_line.setdefault(line, []).append(span.scope)
        self.scopes = {_canonical_scope(span.scope) for span in self.spans}

    def is_blank(self, line: int) -> bool:
        return not (0 < line <= len(self.lines)) or not self.lines[line - 1].strip()

    def containing(self, line: int) -> list[Scope]:
        return self._by_line.get(line, [])

    def innermost(self, line: int) -> list[Scope]:
        found = self.containing(line)
        deepest = max(map(len, found), default=0)
        return [scope for scope in found if len(scope) == deepest]

    def import_names(self) -> dict[int, set[str]]:
        names: dict[int, set[str]] = {}
        for node in ast.walk(ast.parse(self.text)):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            bound = {
                (a.asname or (a.name.split(".")[0] if isinstance(node, ast.Import) else a.name))
                for a in node.names
            }
            for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                names[line] = set(bound)
            for alias in node.names:
                own = alias.asname or (
                    alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name
                )
                for line in range(alias.lineno, (alias.end_lineno or alias.lineno) + 1):
                    names[line] = {own}
        return names


def _covered(exclusive: list[ScopeKey], scopes: list[Scope]) -> bool:
    canonical = [_canonical_scope(scope) for scope in scopes]
    return any(_canonical_scope(k.scope) in canonical for k in exclusive)


def _new_child_allowed(shared: list[ScopeKey], base: _Side, innermost: list[Scope]) -> bool:
    for scope in innermost:
        if scope == (IMPORTS,):
            if any(k.scope in ((), (IMPORTS,)) for k in shared):
                return True
        elif not scope[0].startswith("<") or scope == (PREAMBLE,):
            absent = _canonical_scope(scope) not in base.scopes
            if absent and any(_is_ancestor(k.scope, scope) for k in shared):
                return True
    return False


def _import_deletion_allowed(
    line: int, base: _Side, tip: _Side, names: dict[int, set[str]], holds_symbol: bool
) -> bool:
    if not holds_symbol or base.innermost(line) != [(IMPORTS,)]:
        return False
    deleted = names.get(line, set())
    return "*" not in deleted and not any(
        re.search(rf"\b{re.escape(name)}\b", tip.text) for name in deleted
    )


def _group(path: str, side: Literal["old", "new"], found: list[tuple[int, Scope]]) -> list[Refusal]:
    refusals: list[Refusal] = []
    for line, scope in found:
        last = refusals[-1] if refusals else None
        if last and last.scope == scope and last.last == line - 1:
            refusals[-1] = Refusal(path, last.first, line, scope, side)
        else:
            refusals.append(Refusal(path, line, line, scope, side))
    return refusals


def _sides[T](
    old: str | None, new: str | None, base: T, tip: T
) -> tuple[
    tuple[str | None, Literal["old", "new"], T], tuple[str | None, Literal["old", "new"], T]
]:
    return (old, "old", base), (new, "new", tip)


def check_diff(
    keys: Iterable[LockKey],
    diff: str,
    base_texts: Mapping[str, str],
    tip_texts: Mapping[str, str],
) -> list[Refusal]:
    """The changed lines of a `-U0` diff that no exclusive key allows. Old-side lines are located
    in `base_texts`, new-side lines in `tip_texts`; a path with no key is not this check's."""
    by_path: dict[str, list[LockKey]] = {}
    for held in keys:
        by_path.setdefault(held.key.path, []).append(held)
    whole = {
        path
        for path, held in by_path.items()
        if any(k.mode == LockType.EXCLUSIVE and k.key.kind == "file" for k in held)
    }
    checked = {path for path in by_path if path not in whole}
    refusals: list[Refusal] = []
    for changed in _parse_diff(diff):
        old, new = changed.old, changed.new
        if (old not in checked) and (new not in checked):
            continue
        missing = next(
            (
                (path, side)
                for path, side, texts in _sides(old, new, base_texts, tip_texts)
                if path in checked and path not in texts
            ),
            None,
        )
        if missing:
            refusals.append(
                Refusal(missing[0] or "", 0, 0, (), missing[1], "the text of the file is missing")
            )
            continue
        base = _Side(old or "", base_texts.get(old) if old else None)
        tip = _Side(new or "", tip_texts.get(new) if new else None)
        error = next(
            (
                (path, side, found.parse_error)
                for path, side, found in _sides(old, new, base, tip)
                if path in checked and found.parse_error
            ),
            None,
        )
        if error:
            refusals.append(Refusal(error[0] or "", 0, 0, (), error[1], error[2]))
            continue
        if old in checked:
            refusals += _check_old(old, by_path[old], changed, base, tip)
        if new in checked:
            refusals += _check_new(new, by_path[new], changed, base, tip)
    return refusals


def _exclusive(held: list[LockKey]) -> list[ScopeKey]:
    return [k.key for k in held if k.mode == LockType.EXCLUSIVE]


def _check_old(
    path: str | None, held: list[LockKey], changed: _FileDiff, base: _Side, tip: _Side
) -> list[Refusal]:
    exclusive = _exclusive(held)
    holds_symbol = any(k.kind == "symbol" for k in exclusive)
    names = base.import_names() if holds_symbol and base.spans else {}
    found: list[tuple[int, Scope]] = []
    for old_start, old_count, _, _ in changed.hunks:
        for line in range(old_start, old_start + old_count):
            if base.is_blank(line) or _covered(exclusive, base.containing(line)):
                continue
            if _import_deletion_allowed(line, base, tip, names, holds_symbol):
                continue
            inner = base.innermost(line)
            found.append((line, inner[0] if inner else ()))
    return _group(path or "", "old", found)


def _check_new(
    path: str | None, held: list[LockKey], changed: _FileDiff, base: _Side, tip: _Side
) -> list[Refusal]:
    exclusive = _exclusive(held)
    shared = [k.key for k in held if k.mode == LockType.SHARED]
    found: list[tuple[int, Scope]] = []
    for _, _, new_start, new_count in changed.hunks:
        for line in range(new_start, new_start + new_count):
            if tip.is_blank(line) or _covered(exclusive, tip.containing(line)):
                continue
            inner = tip.innermost(line)
            if not _new_child_allowed(shared, base, inner):
                found.append((line, inner[0] if inner else ()))
    return _group(path or "", "new", found)


def _canon(scope: Scope) -> Scope:
    return tuple(map(canonical_element, scope))


def _scope_key(path: str, scope: Scope) -> str:
    if not scope:
        return path
    if path.endswith(_MARKDOWN):
        return str(ScopeKey(path, "pseudo" if scope == (PREAMBLE,) else "heading", scope))
    return str(ScopeKey(path, "pseudo" if scope[0].startswith("<") else "symbol", scope))


def _duplicates(scope: Scope, located: Iterable[Scope]) -> list[str]:
    """The indexed forms of the first bare heading element of `scope` that names several
    siblings, `[1]` to `[n]`, or none."""
    for depth, element in enumerate(scope):
        if heading_index(element)[1] is not None:
            continue
        indexes = [
            index
            for other in located
            if len(other) > depth
            and _canon(other[:depth]) == _canon(scope[:depth])
            and (parts := heading_index(other[depth]))[0] == element
            and (index := parts[1]) is not None
        ]
        if indexes:
            return [f"{element}[{k}]" for k in range(1, max(indexes) + 1)]
    return []


def _may_add_children(path: str, held: Sequence[LockKey], parent: Scope) -> bool:
    """Whether `held` lets its task add a child to `parent`: a key of either mode on `parent`
    itself, or an exclusive one on `parent` or above it."""
    wanted = _canon(parent)
    for k in held:
        if k.key.path != path:
            continue
        scope = _canon(k.key.scope)
        if scope == wanted or (k.mode == LockType.EXCLUSIVE and wanted[: len(scope)] == scope):
            return True
    return False


def _declares(path: str, held: Sequence[LockKey], scope: Scope) -> bool:
    return any(
        k.key.path == path and k.mode == LockType.EXCLUSIVE and _canon(k.key.scope) == _canon(scope)
        for k in held
    )


def unlocated_keys(
    task_id: str, held: Sequence[LockKey], *trees: Callable[[str], str]
) -> list[str]:
    """One refusal per key of `held` that names nothing in the code. Each of `trees` gives a
    file's text in one tree the key may be located in, `""` for a file that is not there; a key
    passes when any of them locates it, and refuses with what the first one says. A scope that is
    absent passes as a new name when its parent exists and the task holds a key that lets it add
    there, or when the same task declares that parent exclusive as new itself."""
    found = [_refusals_by_key(task_id, held, text_of) for text_of in trees]
    return list(
        dict.fromkeys(
            why
            for key, whys in found[0].items()
            if all(tree[key] for tree in found)
            for why in whys
        )
    )


def _refusals_by_key(
    task_id: str, held: Sequence[LockKey], text_of: Callable[[str], str]
) -> dict[LockKey, list[str]]:
    refusals: dict[LockKey, list[str]] = {}
    for path in dict.fromkeys(k.key.path for k in held if k.key.kind != "file"):
        keys = [k for k in held if k.key.path == path and k.key.kind != "file"]
        text = text_of(path)
        if not text:
            whole = f"declare {path} whole with tm task update {task_id} --set declared_files=[...]"
            missing = f"{task_id}: {path} is not there at its branch's base: {whole}"
            refusals.update({k: [] if _declares(path, held, ()) else [missing] for k in keys})
            continue
        try:
            located = {
                span.scope
                for span in (
                    locate_markdown(text) if path.endswith(_MARKDOWN) else locate_python(text)
                )
            }
        except SyntaxError as exc:
            unparsed = (
                f"{task_id}: {path} does not parse at its branch's base ({exc.msg}, line "
                f"{exc.lineno}): declare {path} whole with tm task update {task_id} "
                "--set declared_files=[...]"
            )
            refusals.update({k: [unparsed] for k in keys})
            continue
        present = {_canon(scope) for scope in located}
        for k in keys:
            refusals[k] = _unlocated(task_id, path, k, held, located, present)
    return refusals


def _unlocated(
    task_id: str,
    path: str,
    held_key: LockKey,
    held: Sequence[LockKey],
    located: set[Scope],
    present: set[Scope],
) -> list[str]:
    key = held_key.key
    if duplicated := _duplicates(key.scope, located):
        return [
            (
                f"{task_id}: {key} names {len(duplicated)} headings of one text in {path}: write "
                f"one of {', '.join(duplicated)}"
            )
        ]
    if _canon(key.scope) in present:
        return []
    parent = key.scope[:-1]
    if not parent or _canon(parent) in present:
        if _may_add_children(path, held, parent):
            return []
        return [
            (
                f"{task_id}: {key} is new in {path} and its parent is not declared: add "
                f"{_scope_key(path, parent)} to shared_files"
            )
        ]
    if _declares(path, held, parent):
        return []
    nearest = parent
    while nearest and _canon(nearest) not in present:
        nearest = nearest[:-1]
    return [
        (
            f"{task_id}: {key} names nothing in {path}: its nearest existing ancestor is "
            f"{_scope_key(path, nearest)}; declare the missing scopes with tm task update "
            f"{task_id} --set declared_files=[...]"
        )
    ]
