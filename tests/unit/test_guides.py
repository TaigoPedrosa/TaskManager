"""Every command a built-in guide prints is a command the CLI has.

An agent runs what the guide shows verbatim, so a renamed command or flag has to fail here rather
than in the agent's terminal.
"""

import functools
import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
import typer.main
from typer.testing import CliRunner

from taskmanager.cli.main import _guide_topics, app
from taskmanager.core.status import Merge
from taskmanager.engine.config import MIGRATIONS, SENSITIVE_AREAS, Gate, ModelsConfig
from taskmanager.engine.snapshot import writes_migration

REQUIRED_TOPICS = {"implement", "review", "fix", "merge", "overview"}
COMMAND_FLOOR = 40

_SPAN = re.compile(r"`([^`\n]+)`")
_STOP = re.compile(r"[|;#]|&&")


def _topics() -> list[str]:
    return sorted(_guide_topics())


def _guide_text(topic: str) -> str:
    return str(files("taskmanager").joinpath(f"guides/{topic}.md").read_text(encoding="utf-8"))


def _snippets(text: str) -> list[str]:
    """Every fenced line and every inline code span, fences and backticks dropped."""
    found: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            found.append(line.strip())
        else:
            found.extend(m.group(1) for m in _SPAN.finditer(line))
    return [s for s in found if s]


@functools.cache
def _tm_commands(text: str) -> tuple[str, ...]:
    commands: list[str] = []
    for snippet in _snippets(text):
        head = _STOP.split(snippet)[0].strip()
        if head.startswith("tm ") and head not in commands:
            commands.append(head)
    return tuple(commands)


@functools.cache
def _tokens(command: str) -> tuple[str, ...]:
    try:
        return tuple(shlex.split(command)[1:])
    except ValueError:
        return tuple(command.split()[1:])


def _resolve(tokens: Sequence[str]) -> tuple[str, Any, tuple[str, ...]]:
    return _resolved(tuple(tokens))


@functools.cache
def _root_command() -> Any:
    return typer.main.get_command(app)


@functools.cache
def _resolved(tokens: tuple[str, ...]) -> tuple[str, Any, tuple[str, ...]]:
    """Walk the typer app down to the command the tokens name, returning it and the rest.

    Typer builds its own click-compatible classes rather than click's own, so a group is what
    carries subcommands, not what passes an isinstance check.
    """
    cmd: Any = _root_command()
    named = ["tm"]
    rest = list(tokens)
    while getattr(cmd, "commands", None) and rest and not rest[0].startswith("-"):
        sub = cmd.commands.get(rest[0])
        assert sub is not None, f"`{' '.join(named)}` has no subcommand {rest[0]!r}"
        named.append(rest.pop(0))
        cmd = sub
    return " ".join(named), cmd, tuple(rest)


def _accepted_flags(cmd: Any) -> set[str]:
    flags = {"--help"}
    for param in cmd.params:
        flags.update(param.opts)
        flags.update(param.secondary_opts)
    return flags


_CASES = [(topic, cmd) for topic in _topics() for cmd in _tm_commands(_guide_text(topic))]


def test_every_topic_has_a_guide_file() -> None:
    topics = _topics()
    assert REQUIRED_TOPICS <= set(topics), f"missing role guides: {REQUIRED_TOPICS - set(topics)}"
    for topic in topics:
        assert _guide_text(topic).strip(), f"guide '{topic}' is empty"


@pytest.mark.parametrize("topic", _topics())
def test_guide_opens_with_a_title_and_a_one_sentence_blurb(topic: str) -> None:
    """`tm guide` lists a topic by the paragraph under its title, so that paragraph is one sentence."""
    text = _guide_text(topic)
    first, *_ = text.splitlines()
    assert first.startswith("# "), f"guide '{topic}' does not open with a `# ` title"

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    assert len(paragraphs) >= 2, f"guide '{topic}' has no paragraph under its title"
    blurb = paragraphs[1]
    assert "\n" not in blurb, f"guide '{topic}' blurb is more than one line: {blurb!r}"
    assert blurb.endswith("."), f"guide '{topic}' blurb is not a sentence: {blurb!r}"
    assert ". " not in blurb, f"guide '{topic}' blurb is more than one sentence: {blurb!r}"


def test_the_guides_show_enough_commands_to_be_worth_checking() -> None:
    """A collection that silently shrinks to nothing would leave every case below green."""
    assert len(_CASES) >= COMMAND_FLOOR, f"only {len(_CASES)} `tm` commands found in the guides"
    for topic in _topics():
        assert _tm_commands(_guide_text(topic)), f"guide '{topic}' shows no `tm` command"


def _assert_command_exists(where: str, command: str) -> None:
    tokens = _tokens(command)
    if not tokens:
        return
    name, cmd, rest = _resolve(tokens)
    accepted = _accepted_flags(cmd)
    for token in rest:
        if token == "--":
            # What follows is the wrapped command's own arguments, not this command's flags.
            break
        if not token.startswith("-"):
            continue
        flag = token.split("=", 1)[0]
        assert flag in accepted, f"`{name}` has no flag {flag} ({where} shows `{command}`)"


@pytest.mark.parametrize("topic,command", _CASES, ids=[f"{t}:{c}" for t, c in _CASES])
def test_guide_command_exists(topic: str, command: str) -> None:
    _assert_command_exists(f"{topic}.md", command)


def test_every_tm_wave_verb_and_flag_is_shown_in_a_guide() -> None:
    """A dispatcher running discovery by hand learns the wave verbs from the guides alone."""
    shown: dict[str, set[str]] = {}
    for topic in _topics():
        for command in _tm_commands(_guide_text(topic)):
            name, _, rest = _resolve(_tokens(command))
            shown.setdefault(name, set()).update(t.split("=", 1)[0] for t in rest)
    _, wave, _ = _resolve(["wave"])
    missing = []
    for verb, cmd in wave.commands.items():
        name = f"tm wave {verb}"
        if name not in shown:
            missing.append(name)
        missing += [
            f"{name} {param.opts[0]}"
            for param in cmd.params
            if param.opts[0].startswith("--")
            and not param.hidden
            and param.opts[0] not in {"--path", "--help"}
            and not shown.get(name, set()).intersection(param.opts)
        ]
    assert missing == []


RETIRED = (
    "tm run start",
    "tm run stop",
    "tm run heartbeat",
    "NOT_STARTED",
    "WAITING_FIXES",
    "IN_FLIGHT",
    ":hold",
    "external_blockers",
    "--release",
    "maxFixRounds",
)

CLOSING_VERBS = {
    "implement": "tm task complete <task-id> --agent <name> --token <token>",
    "fix": "tm task complete <node-id> --agent <name> --token <token>",
    "review": "tm task review <node-id> --agent <name> --token <token> --approve",
    "merge": "tm job resume <job> --agent <name> --token <token>",
}

WORKFLOW = Path(__file__).resolve().parents[2] / "plugin" / "workflows" / "tm-wave.js"


@pytest.mark.parametrize("topic", _topics())
def test_guide_carries_no_retired_lifecycle_vocabulary(topic: str) -> None:
    text = _guide_text(topic)
    assert [word for word in RETIRED if word in text] == []


@pytest.mark.parametrize("topic,verb", sorted(CLOSING_VERBS.items()))
def test_role_guide_shows_the_verb_that_closes_its_step(topic: str, verb: str) -> None:
    assert verb in _guide_text(topic)


DISPATCH_HOUSE_RULES = (
    "never asks the owner a question in chat",
    "Never ask the owner a question in chat",
    "only the user stops it",
    "it still ticks, at the ceiling",
)


HOUSE_STYLE = (
    *DISPATCH_HOUSE_RULES,
    "docstring the fix touches",
    "narrates history",
    "One line per defect",
    "no praise",
    "never name a ruling, task, review or round",
)


@pytest.mark.parametrize("topic", _topics())
def test_built_in_guide_leaves_house_style_to_the_project_addendum(
    topic: str, rendered: Callable[[str], str]
) -> None:
    text = rendered(topic)
    assert [phrase for phrase in HOUSE_STYLE if phrase in text] == []


def test_dispatch_guide_names_every_argument_tm_wave_reads() -> None:
    read = set(re.findall(r"\bA\.([A-Za-z]+)", WORKFLOW.read_text(encoding="utf-8")))
    assert read, "no argument found in the workflow script"
    text = _guide_text("dispatch")
    assert sorted(arg for arg in read if f"`{arg}`" not in text) == []


REPO = Path(__file__).resolve().parents[2]
DOCS = (
    "README.md",
    "plugin/agents/tm-op.md",
    "plugin/commands/board.md",
    "plugin/commands/init.md",
    "plugin/commands/task.md",
    "plugin/commands/tm.md",
    "plugin/skills/dispatcher/SKILL.md",
    "plugin/skills/init/SKILL.md",
    "plugin/skills/taskmanager/SKILL.md",
)


def _doc_text(doc: str) -> str:
    return (REPO / doc).read_text(encoding="utf-8")


_DOC_CASES = [
    (doc, cmd)
    for doc in DOCS
    for cmd in _tm_commands(_doc_text(doc))
    if not _tokens(cmd)[:1] or not _tokens(cmd)[0].startswith("$")
]


def test_the_docs_show_enough_commands_to_be_worth_checking() -> None:
    assert len(_DOC_CASES) >= 15, f"only {len(_DOC_CASES)} `tm` commands found in the shipped docs"


@pytest.mark.parametrize("doc,command", _DOC_CASES, ids=[f"{d}:{c}" for d, c in _DOC_CASES])
def test_doc_command_exists(doc: str, command: str) -> None:
    _assert_command_exists(doc, command)


@pytest.mark.parametrize("doc", DOCS)
def test_doc_carries_no_retired_lifecycle_vocabulary(doc: str) -> None:
    text = _doc_text(doc)
    assert [word for word in RETIRED if word in text] == []


_OWNED_VERBS = ("tm task complete", "tm task review", "tm task release", "tm job resume")
_OWNED_CASES = [
    (where, cmd)
    for where, text in [
        *((f"{t}.md", _guide_text(t)) for t in _topics()),
        *((d, _doc_text(d)) for d in DOCS),
    ]
    for cmd in _tm_commands(text)
    if cmd.startswith(_OWNED_VERBS) and "--agent" in cmd
]


def test_the_docs_show_enough_owned_closes_to_be_worth_checking() -> None:
    assert len(_OWNED_CASES) >= 15, f"only {len(_OWNED_CASES)} closes naming --agent found"


@pytest.mark.parametrize("where,command", _OWNED_CASES, ids=[f"{w}:{c}" for w, c in _OWNED_CASES])
def test_a_close_that_names_its_agent_names_its_claim_s_token(where: str, command: str) -> None:
    """An agent name repeats across claims of one node; only the token tells this claim apart."""
    assert "--token" in command, f"{where} shows `{command}`"


@pytest.fixture
def rendered(fresh_estate: Path) -> Callable[[str], str]:
    """`tm guide <topic>` as an agent reads it, on an estate with no addendum."""
    runner = CliRunner()

    def render(topic: str) -> str:
        result = runner.invoke(app, ["guide", topic, "-C", str(fresh_estate)])
        assert result.exit_code == 0, result.output
        return result.stdout

    return render


_MERGE_VALUE = re.compile(r"(?:\bmerge: |\bmerge=|--merge )(\w+)")
_TEXTS = [
    *((f"{t}.md", _guide_text(t)) for t in _topics()),
    *((d, _doc_text(d)) for d in DOCS),
]


@pytest.mark.parametrize("where,text", _TEXTS, ids=[w for w, _ in _TEXTS])
def test_every_merge_value_a_guide_or_doc_shows_is_one_tm_accepts(where: str, text: str) -> None:
    assert sorted(set(_MERGE_VALUE.findall(text)) - {m.value for m in Merge}) == []


RETIRED_TARGET_WORDING = (
    "on `main`",
    "reaches `main`",
    "reach `main`",
    "up to `main`",
    "To `main`",
    "push to `main`",
    "a red `main`",
    "a `main` that",
    "`HEAD:main`",
    "local `main`",
    "`origin/main` by default",
    "`main` means that repository's",
    "unset when none was",
    "sets no ref",
    "with a `main` branch",
    "a clone with origin/main",
)


@pytest.mark.parametrize("where,text", _TEXTS, ids=[w for w, _ in _TEXTS])
def test_no_guide_or_doc_says_a_chain_ends_on_main(where: str, text: str) -> None:
    """A spec lands on its own target branch; `main` is only the default one."""
    assert [phrase for phrase in RETIRED_TARGET_WORDING if phrase in text] == []


_DATED_CLAUDE_ID = re.compile(r"claude-(haiku|sonnet|opus|fable)-\d")


@pytest.mark.parametrize("where,text", _TEXTS, ids=[w for w, _ in _TEXTS])
def test_no_guide_or_doc_shows_a_dated_claude_model_id(where: str, text: str) -> None:
    assert _DATED_CLAUDE_ID.findall(text) == []


def test_the_plan_guide_example_routes_on_a_current_model_id() -> None:
    assert "acceptable_models: [standard]" in _guide_text("plan")


def test_plan_guide_shows_the_sensitive_key_with_every_area_tm_accepts_and_the_migration_rule(
    rendered: Callable[[str], str],
) -> None:
    """The areas and the migration path are read off the guide, so it cannot drift from what the
    validator accepts or what `writes_migration` matches."""
    lines = rendered("plan").splitlines()
    areas = next(ln for ln in lines if "`sensitive_areas`" in ln)
    assert [area for area in SENSITIVE_AREAS if f"`{area}`" not in areas] == []
    line = next(ln for ln in lines if "`repos.<repo>.migrations`" in ln)
    marker = re.search(r"`repos\.<repo>\.migrations` \(`([^`]+)` among them unless set\)", line)
    assert marker is not None, line
    assert marker.group(1) in MIGRATIONS
    assert writes_migration(["api/migrations/0001_tenants.py"], [marker.group(1)])


def test_readme_quickstart_script_line_sets_the_gate(tmp_path: Path) -> None:
    line = next(
        m.group(1) for m in _SPAN.finditer(_doc_text("README.md")) if "tm init --yes" in m.group(1)
    )
    args = shlex.split(line.replace("<your test command>", "true"))[1:]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    runner = CliRunner()
    result = runner.invoke(app, [*args, "-C", str(tmp_path)])
    assert result.exit_code == 0, result.output
    got = runner.invoke(app, ["config", "get", "repos...gates.main.command", "-C", str(tmp_path)])
    assert got.exit_code == 0, got.output
    assert got.stdout.strip() == "true"


def test_guide_lists_and_prints_intake(tmp_path: Path, rendered: Callable[[str], str]) -> None:
    listed = CliRunner().invoke(app, ["guide", "-C", str(tmp_path)])
    assert listed.exit_code == 0, listed.output
    assert any(line.startswith("intake: ") for line in listed.stdout.splitlines()), listed.stdout
    assert rendered("intake").startswith("# ")


STACK_WORDS = ("pytest", "ruff", "mypy", "uv run", "npm", "JUnit")
_EXAMPLE = re.compile(r"<!-- tm:example -->\s*```yaml\n.*?```", re.DOTALL)


@pytest.mark.parametrize("topic", _topics())
def test_guide_names_no_stack_outside_the_worked_example(
    topic: str, rendered: Callable[[str], str]
) -> None:
    """tm assumes no language, runner or report format; only the example, whose context names its
    stack, may show one."""
    text = _EXAMPLE.sub("", rendered(topic))
    assert [word for word in STACK_WORDS if word in text] == []


RETIRED_MODEL_AND_CHECK_WORDING = (
    "model family",
    "`model` family",
    "`haiku`",
    "`sonnet`",
    "`opus`",
    "`fable`",
    "never below",
    "symbol_signature",
    "ast_export",
    "selects only markup",
    "markup by class",
)


@pytest.mark.parametrize("where,text", _TEXTS, ids=[w for w, _ in _TEXTS])
def test_no_guide_or_doc_routes_on_a_model_family_or_names_a_retired_check(
    where: str, text: str
) -> None:
    assert [phrase for phrase in RETIRED_MODEL_AND_CHECK_WORDING if phrase in text] == []


def test_overview_names_every_gate_key_tm_reads(rendered: Callable[[str], str]) -> None:
    line = next(ln for ln in rendered("overview").splitlines() if ln.startswith("A gate is `{"))
    shape = line.split("`", 2)[1]
    assert sorted(shape.strip("{}").split(", ")) == sorted(Gate.model_fields)


def test_dispatch_guide_names_every_models_config_key(rendered: Callable[[str], str]) -> None:
    text = rendered("dispatch")
    assert [k for k in ModelsConfig.model_fields if f"`models.{k}`" not in text] == []


def test_merge_guide_has_a_row_for_every_reason_a_job_stops_for_an_agent(
    rendered: Callable[[str], str],
) -> None:
    from taskmanager.core.status import JobKind
    from taskmanager.engine import merge as merge_runner
    from taskmanager.engine.merge.resume import RESUME_AT
    from taskmanager.engine.merge.stops import OWNER_STOPS

    source = "".join(p.read_text() for p in Path(merge_runner.__file__).parent.glob("*.py"))
    stops = set(re.findall(r'_needs_agent\(\s*job,\s*"([^"]+)"', source))
    assert {"gate timeout", "unattributed"} <= stops - OWNER_STOPS
    assert OWNER_STOPS <= stops
    assert stops - set(RESUME_AT[JobKind.MERGE]) - set(RESUME_AT[JobKind.SYNC]) == set()
    text = rendered("merge")

    def has_entry(reason: str) -> bool:
        return re.search(rf"^- `{reason}`: ", text, re.MULTILINE) is not None

    assert [reason for reason in sorted(stops - OWNER_STOPS) if not has_entry(reason)] == []
    assert [reason for reason in sorted(OWNER_STOPS) if has_entry(reason)] == []
    assert "conflict" not in RESUME_AT[JobKind.MERGE]
    assert has_entry("target moved")


def test_no_guide_or_brief_asks_for_red_checks() -> None:
    root = Path(__file__).parents[2]
    files = [
        *(root / "src/taskmanager/guides").glob("*.md"),
        *(root / "plugin/skills").glob("**/SKILL.md"),
        *(root / "plugin/commands").glob("*.md"),
        root / "plugin/workflows/tm-wave.js",
    ]
    assert len(files) > 5
    for file in files:
        text = file.read_text(encoding="utf-8")
        assert "red-check" not in text and "--red " not in text, file


def test_the_review_guide_never_sends_a_reviewer_to_the_brief() -> None:
    text = files("taskmanager").joinpath("guides/review.md").read_text(encoding="utf-8")
    assert "tm render" not in text and "tm note list" not in text


def test_no_guide_states_an_exact_test_count() -> None:
    root = Path(__file__).parents[2] / "src/taskmanager/guides"
    for file in root.glob("*.md"):
        text = file.read_text(encoding="utf-8")
        assert not re.search(r"exactly.{0,40}test|test.{0,40}exactly", text, re.IGNORECASE), file


@pytest.mark.parametrize("where", ["dispatch.md", "plugin/skills/dispatcher/SKILL.md"])
def test_dispatch_text_never_arms_a_loop(where: str, rendered: Callable[[str], str]) -> None:
    text = " ".join((rendered("dispatch") if where == "dispatch.md" else _doc_text(where)).split())
    for gone in ("/loop", "tick_min", "tick_max", "wakeup", "next wake", "--once", "--keepalive"):
        assert gone not in text
