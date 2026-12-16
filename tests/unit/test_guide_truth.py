"""A name a text shows that tm does not have fails a test naming the text and the word.

Every name is read from tm's own enums, landing table, config schema and command tree, never from
a list copied into a test.
"""

import difflib
import re
import types
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import pytest
from pydantic import BaseModel
from test_guides import _SPAN, _assert_command_exists, _tm_commands, _tokens

from taskmanager.core.status import (
    Action,
    DecisionEffect,
    DecisionStatus,
    DisplayStatus,
    Event,
    FindingState,
    JobKind,
    JobState,
    Outcome,
    Phase,
    Severity,
    Status,
)
from taskmanager.engine import merge as merge_runner
from taskmanager.engine.config import (
    KEYS,
    LEASE_TTL_DEFAULTS,
    TIERS,
    ProjectConfig,
)
from taskmanager.engine.merge.resume import RESUME_AT

REPO = Path(__file__).resolve().parents[2]
GUIDE_FILES = sorted((REPO / "src/taskmanager/guides").glob("*.md"))
MARKDOWN_FILES = [
    *GUIDE_FILES,
    *sorted((REPO / "plugin/skills").rglob("*.md")),
    *sorted((REPO / "plugin/commands").glob("*.md")),
]
WORKFLOW = REPO / "plugin/workflows/tm-wave.js"
TEXT_FILES = [*MARKDOWN_FILES, WORKFLOW]


def _name(path: Path) -> str:
    return str(path.relative_to(REPO))


STATES = {str(s) for enum in (Status, DisplayStatus, Phase, DecisionStatus) for s in enum}
_NEEDS_AGENT_REASON = re.compile(r'_needs_agent\(\s*job,\s*"([^"]+)"')
LANDING_REASONS = (
    set(RESUME_AT[JobKind.MERGE])
    | set(RESUME_AT[JobKind.SYNC])
    | set(
        _NEEDS_AGENT_REASON.findall(
            "".join(p.read_text() for p in sorted(Path(merge_runner.__file__).parent.glob("*.py")))
        )
    )
)
VOCABULARY = {
    str(v)
    for enum in (Action, Outcome, JobState, Event, FindingState, Severity, DecisionEffect)
    for v in enum
} | LANDING_REASONS

# Words in capitals a text may show that are no tm state: git and shell names, and the example
# id the plan guide builds its worked tree from.
NOT_STATES = {"HEAD", "PATH", "NOTIFY"}
NOT_STATE_PREFIXES = ("TM_", "TASKMANAGER")
# A dotted span ending in one of these is a file or a host, not a config key.
FILE_SUFFIXES = {
    "db",
    "sh",
    "json",
    "yaml",
    "yml",
    "md",
    "js",
    "py",
    "log",
    "lock",
    "toml",
    "txt",
    "com",
}

_CAPS = re.compile(r"[A-Z][A-Z_]+")
_DOTTED = re.compile(r"[a-z_]+(?:\.[\w<>*-]+)+")
_FIELD_VALUE = re.compile(r"(action|outcome|reason|state|status): (\S+)")
_CONFIG_VERB = re.compile(r"^tm config (?:set|get|unset) (\S+)")
_FLAG_VALUE = {"--outcome": {str(o) for o in Outcome}, "--to": {str(s) for s in Status}}
_TABLE_ROW = re.compile(r"^\| `([^`]+)` \|")


def _walk(ann: Any, parts: list[str], owner: tuple[str, str] | None = None) -> bool:
    """Whether `parts` names a key below `ann`, a dict's key being any name or a `<placeholder>`."""
    if not parts:
        return True
    origin = get_origin(ann)
    if origin is Annotated:
        return _walk(get_args(ann)[0], parts, owner)
    if origin in (Union, types.UnionType):
        return any(_walk(arg, parts, owner) for arg in get_args(ann))
    if origin is dict:
        key_type, value_type = get_args(ann)
        segment = parts[0]
        placeholder = segment.startswith("<") or segment == "*"
        known = {
            ("ProjectConfig", "lease_ttl"): set(LEASE_TTL_DEFAULTS),
            ("HarnessConfig", "models"): set(TIERS),
        }.get(owner or ("", ""))
        if known is not None and not placeholder and segment not in known:
            return False
        if (
            get_origin(key_type) is Literal
            and not placeholder
            and segment not in get_args(key_type)
        ):
            return False
        return _walk(value_type, parts[1:])
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        field = ann.model_fields.get(parts[0])
        return field is not None and _walk(field.annotation, parts[1:], (ann.__name__, parts[0]))
    return False


def config_key_exists(key: str) -> bool:
    return _walk(ProjectConfig, key.split("."))


_ROOTS = set(ProjectConfig.model_fields)


def _is_config_path(token: str) -> bool:
    root, _, rest = token.partition(".")
    return root in _ROOTS and bool(rest) and token.rsplit(".", 1)[1] not in FILE_SUFFIXES


def _inline_spans(text: str) -> list[str]:
    spans: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced:
            spans.extend(m.group(1) for m in _SPAN.finditer(line))
    return spans


def _state_problem(word: str) -> str | None:
    if word in STATES or word in NOT_STATES or word.startswith(NOT_STATE_PREFIXES):
        return None
    return f"`{word}` is no state tm has"


def _markdown_problems(text: str) -> list[str]:
    problems: list[str] = []
    for span in _inline_spans(text):
        if _CAPS.fullmatch(span):
            if problem := _state_problem(span):
                problems.append(problem)
        elif found := _FIELD_VALUE.fullmatch(span):
            problems.extend(_field_problems(found[1], found[2]))
        elif _DOTTED.fullmatch(span) and _is_config_path(span) and not config_key_exists(span):
            problems.append(f"`{span}` is no config key tm has")
    for command in _tm_commands(text):
        problems.extend(_command_problems(command))
    in_reasons = False
    for line in text.splitlines():
        if line.startswith("| Stopped for"):
            in_reasons = True
        elif not line.startswith("|"):
            in_reasons = False
        elif in_reasons and (row := _TABLE_ROW.match(line)) and row[1] not in LANDING_REASONS:
            problems.append(f"`{row[1]}` is no reason a landing stops for")
    return problems


def _field_problems(field: str, value: str) -> list[str]:
    allowed = {
        "action": {str(a) for a in Action},
        "outcome": {str(o) for o in Outcome},
        "reason": LANDING_REASONS,
        "state": STATES,
        "status": STATES,
    }[field]
    value = value.strip(".,;:")
    return [] if value in allowed else [f"`{field}: {value}`: {value} is no {field} tm has"]


def _command_problems(command: str) -> list[str]:
    problems: list[str] = []
    tokens = command.split()
    found = _CONFIG_VERB.match(command)
    if (
        found
        and not found[1].startswith(("<", "$"))
        and not config_key_exists(found[1])
        and found[1] not in KEYS
    ):
        problems.append(f"`{command}`: {found[1]} is no config key tm has")
    for flag, allowed in _FLAG_VALUE.items():
        if flag in tokens and tokens.index(flag) + 1 < len(tokens):
            value = tokens[tokens.index(flag) + 1].strip("`.,;")
            if not value.startswith(("<", "$")) and value not in allowed:
                problems.append(f"`{command}`: {value} is no value {flag} takes")
    return problems


_QUOTED_CAPS = re.compile(r"'([A-Z][A-Z_]+)'")
_PREFIXED_CAPS = re.compile(r"\b(?:WAITING|BLOCKED_BY)_[A-Z_]+\b")
_DOTTED_WORD = re.compile(r"\b[a-z_]+(?:\.[\w<>*-]+)+")
_COMPARED = re.compile(r"(?<!typeof r\.data)\.(action|state|status)\s*[!=]==\s*'([A-Za-z_]+)'")
_WORKFLOW_TM = re.compile(r"\btm((?: [a-z][a-z-]*)+)")


def _workflow_problems(text: str) -> list[str]:
    """The workflow's prompts are JavaScript strings, so names are read from the whole file: a
    state is a quoted word in capitals or one with a state prefix, and a compared value is the
    action, job state or status the comparison names."""
    text = text.replace("${TM}", "tm")
    problems = [
        f"`{word}` is no state tm has"
        for word in sorted({*_QUOTED_CAPS.findall(text), *_PREFIXED_CAPS.findall(text)})
        if word not in STATES
    ]
    allowed = {
        "action": {str(a) for a in Action},
        "state": {str(j) for j in JobState},
        "status": STATES,
    }
    for field, value in sorted(set(_COMPARED.findall(text))):
        if value not in allowed[field]:
            problems.append(f"`{field} === '{value}'`: {value} is no {field} tm has")
    for token in sorted(set(_DOTTED_WORD.findall(text))):
        if _is_config_path(token) and not config_key_exists(token):
            problems.append(f"`{token}` is no config key tm has")
    return problems


def workflow_commands(text: str) -> list[str]:
    """Each `tm <command> ...` the workflow's strings and comments show, read as far as tm has
    the words: the words after it are prose, except one that is nearly a command tm lacks."""
    import typer.main

    from taskmanager.cli.main import app

    root: Any = typer.main.get_command(app)
    shown: set[str] = set()
    for found in _WORKFLOW_TM.finditer(text.replace("${TM}", "tm")):
        cmd, path = root, ["tm"]
        for word in found[1].split():
            commands = getattr(cmd, "commands", None) or {}
            if word in commands:
                cmd = commands[word]
                path.append(word)
            else:
                if difflib.get_close_matches(word, commands, 1, 0.8):
                    shown.add(" ".join([*path, word]))
                break
        if len(path) > 1:
            shown.add(" ".join(path))
    return sorted(shown)


def test_a_text_naming_a_state_tm_lacks_fails_and_one_naming_real_names_passes() -> None:
    assert _markdown_problems("A node is `WAITING_REVEIW` until it clears.")
    assert _markdown_problems("It is `STUCK` for good.")
    assert _markdown_problems("`action: reviw` claims nothing.")
    assert _markdown_problems("Set `lease_ttl.review2` or `repos.<repo>.gates.mian`.")
    assert _markdown_problems("Run `tm config set max_fix_round 3`.")
    assert _markdown_problems("Run `tm task reset x --to READYY`.")
    assert _workflow_problems("a node is BLOCKED_BY_MOON")
    assert _workflow_problems("if (s.status === 'READYY') {}")
    assert _workflow_problems("new Set(['FINISHED'])")
    assert _workflow_problems("if (c.action === 'merg') {}")
    assert (
        _markdown_problems(
            "A node is `WAITING_REVIEW`, `READY` or `HEAD`; `action: review`; "
            "`lease_ttl.<action>`, `repos.<repo>.gates.main.command`, `models.strong`, "
            "`harnesses.<name>.models.<tier>`, `archive.db`; run `tm config set verify_timeout 9`."
        )
        == []
    )


@pytest.mark.parametrize("path", TEXT_FILES, ids=_name)
def test_every_name_a_text_shows_exists_in_tm(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    found = _workflow_problems(text) if path == WORKFLOW else _markdown_problems(text)
    assert sorted(set(found)) == [], f"{_name(path)} names what tm does not have"


_MARKDOWN_COMMANDS = [
    (_name(p), cmd)
    for p in MARKDOWN_FILES
    for cmd in _tm_commands(p.read_text(encoding="utf-8"))
    if not _tokens(cmd)[:1] or not _tokens(cmd)[0].startswith("$")
]


def test_the_texts_show_enough_commands_to_be_worth_checking() -> None:
    assert len(_MARKDOWN_COMMANDS) >= 100, len(_MARKDOWN_COMMANDS)
    assert len(workflow_commands(WORKFLOW.read_text(encoding="utf-8"))) >= 10


@pytest.mark.parametrize(
    "where,command", _MARKDOWN_COMMANDS, ids=[f"{w}:{c}" for w, c in _MARKDOWN_COMMANDS]
)
def test_every_command_and_flag_a_skill_command_or_guide_shows_exists(
    where: str, command: str
) -> None:
    _assert_command_exists(where, command)


def test_every_command_the_workflow_shows_exists() -> None:
    for command in workflow_commands(WORKFLOW.read_text(encoding="utf-8")):
        _assert_command_exists("tm-wave.js", command)


def test_a_command_the_workflow_misspells_is_found() -> None:
    assert "tm task strat" in workflow_commands("run tm task strat now")
    assert "tm task start" in workflow_commands("run tm task start now")


@pytest.mark.parametrize("guide", GUIDE_FILES, ids=lambda p: p.name)
def test_no_guide_has_a_comma_before_a_full_stop(guide: Path) -> None:
    assert re.findall(r"[^\s.,`]+,\.(?!\.)", guide.read_text()) == []


def test_the_implement_guide_does_not_advise_a_note_for_a_task_that_holds_no_row() -> None:
    text = (REPO / "src/taskmanager/guides/implement.md").read_text()

    assert "which earns a note" not in text
