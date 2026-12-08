"""Each role's guide shows every way tm lets that role's step end.

The ways a command can end a step are read from its own parameters, so a flag added to one of
these commands becomes a required exit of every role that uses it.
"""

import functools

import pytest
from test_guides import _guide_text, _resolve, _tm_commands, _tokens

# Flags that choose no way of ending: identity of the lease, the estate path, help.
SHARED = {"--agent", "--token", "--path", "--help"}
# Flags that only complete another flag's exit, and the flag that carries each.
COMPANIONS = {
    "--option": "--decision",
    "--recommend": "--decision",
    "--command": "--needs",
    "--tip-failing": "--push",
    "--base-failing": "--push",
}
# A companion a command line shows after the flag it completes: `--command` is cut at the first
# `|` of an option's value by the command reader, and `--push` is refused without the two sets.
# Only these are required beside their flag.
REQUIRED_BESIDE = ("--command", "--tip-failing", "--base-failing")
# A flag that picks the stage a blocked release waits at is no exit of its own.
MODIFIERS = {"--blocked", "--stage"}
# The flag a role's guide need not show because the command's exit does not apply to that role.
ROLE_EXITS: dict[str, list[tuple[str, set[str]]]] = {
    "implement": [
        ("tm task complete", {"--superseded-by", "--unchanged"}),
        ("tm task release", set()),
    ],
    "fix": [("tm task complete", {"--superseded-by", "--unchanged"}), ("tm task release", set())],
    "review": [("tm task review", set()), ("tm task release", set())],
    "investigate": [("tm task complete", set()), ("tm task release", set())],
    "merge": [("tm job resume", set())],
}


@functools.cache
def _flags(name: str) -> tuple[str, ...]:
    _, cmd, _ = _resolve(name.split()[1:])
    flags: list[str] = []
    for param in cmd.params:
        flags.extend(o for o in param.opts if o.startswith("--"))
    return tuple(flags)


def _exits(name: str, excluded: set[str]) -> list[tuple[str, ...]]:
    """Each way `name` ends a step, as the flags a command line shows for it."""
    forms: list[tuple[str, ...]] = [()]
    for flag in _flags(name):
        if flag in SHARED | COMPANIONS.keys() | MODIFIERS | excluded:
            continue
        forms.append((flag, *(c for c in REQUIRED_BESIDE if COMPANIONS[c] == flag)))
    return forms


def _shows(name: str, form: tuple[str, ...], text: str) -> bool:
    for command in _tm_commands(text):
        tokens = _tokens(command)
        resolved, _, rest = _resolve(tokens)
        if resolved != name:
            continue
        exit_flags = set(_flags(name)) - SHARED - COMPANIONS.keys() - {"--stage"}
        shown = {t.split("=", 1)[0] for t in rest if t.startswith("--")}
        if form:
            if set(form) <= shown:
                return True
        elif {"--agent", "--token"} <= shown and not shown & exit_flags:
            return True
    return False


def missing_exits(role: str, text: str) -> list[str]:
    """The exits of `role` that `text` shows no command for, each worded as the command line."""
    missing = []
    for name, excluded in ROLE_EXITS[role]:
        for form in _exits(name, excluded):
            if not _shows(name, form, text):
                missing.append(" ".join([name, *form]))
    return missing


@pytest.mark.parametrize("role", sorted(ROLE_EXITS))
def test_a_guide_shows_every_way_tm_lets_its_step_end(role: str) -> None:
    missing = missing_exits(role, _guide_text(role))
    assert not missing, f"guides/{role}.md shows no command for: {', '.join(missing)}"


def _without(name: str, form: tuple[str, ...], text: str) -> str:
    """`text` with every line that shows `form` of `name` dropped, a code block's line or a prose line."""
    kept = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
            kept.append(line)
        elif not _shows(name, form, f"`{line}`" if fenced else line):
            kept.append(line)
    return "\n".join(kept)


@pytest.mark.parametrize("role", sorted(ROLE_EXITS))
def test_the_checker_fails_a_guide_missing_one_exit(role: str) -> None:
    text = _guide_text(role)
    for name, excluded in ROLE_EXITS[role]:
        for form in _exits(name, excluded):
            absent = " ".join([name, *form])
            assert absent in missing_exits(role, _without(name, form, text)), (
                f"dropping every line that shows `{absent}` from guides/{role}.md was not caught"
            )


def test_the_exits_come_from_the_commands_own_parameters() -> None:
    release = {" ".join(form) for form in _exits("tm task release", set())}
    assert {"", "--depends", "--decision", "--needs --command"} <= release
    resume = {" ".join(form) for form in _exits("tm job resume", set())}
    assert {"", "--own-defect", "--push --tip-failing --base-failing"} <= resume
    review = {" ".join(form) for form in _exits("tm task review", set())}
    assert {"", "--approve", "--reject", "--clean"} <= review
    complete = {" ".join(form) for form in _exits("tm task complete", set())}
    assert {"", "--superseded-by", "--unchanged"} <= complete
