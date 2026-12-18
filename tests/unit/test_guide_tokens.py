import re
from importlib.resources import files
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import (
    _GUIDE_TOKEN,
    _guide_token_values,
    _guide_topics,
    _render_guide,
    app,
)
from taskmanager.engine.config import LEASE_TTL_DEFAULTS, ConfigStore

runner = CliRunner()

REPO = Path(__file__).resolve().parents[2]
GUIDES = sorted(p.name[: -len(".md")] for p in (REPO / "src/taskmanager/guides").glob("*.md"))
OTHER_TEXTS = [
    *sorted((REPO / "plugin/skills").rglob("*.md")),
    *sorted((REPO / "plugin/commands").glob("*.md")),
    REPO / "plugin/workflows/tm-wave.js",
]

KEYS_WITH_TOKENS = [
    "verify_timeout",
    "verify_jobs",
    "verify_budget",
    "max_step_failures",
    "max_investigations",
    "max_merge_attempts",
    "max_fix_rounds.task",
    "max_fix_rounds.container",
    "dispatch.slots",
    "dispatch.max_strong",
    "dispatch.wave_size",
    *(f"lease_ttl.{action}" for action in LEASE_TTL_DEFAULTS),
]

# What follows a key inside its own clause: a digit or a spelled-out count or duration.
LITERAL_AFTER_KEY = re.compile(
    r"\d|\b(?:one|two|three|four|five|six|seven|eight|nine|ten)\b"
    r"|\bhours?\b",
    re.IGNORECASE,
)


@pytest.fixture
def root(fresh_estate: Path) -> Path:
    return fresh_estate


def guide_text(topic: str) -> str:
    return (REPO / f"src/taskmanager/guides/{topic}.md").read_text(encoding="utf-8")


def clause_after(text: str, key: str) -> list[str]:
    """The text after each mention of `key`, up to the end of its clause."""
    clauses = []
    for m in re.finditer(rf"(?<![\w.]){re.escape(key)}(?![\w])", text):
        tail = text[m.end() : m.end() + 80].lstrip("` ")
        clauses.append(re.split(r"[.;:)\n]", tail, maxsplit=1)[0])
    return clauses


def literal_beside_key(text: str) -> list[tuple[str, str]]:
    found = []
    for key in KEYS_WITH_TOKENS:
        for clause in clause_after(text, key):
            if LITERAL_AFTER_KEY.search(_GUIDE_TOKEN.sub("", clause)):
                found.append((key, clause.strip()))
    return found


def test_every_token_in_a_guide_is_one_tm_renders(tmp_path: Path) -> None:
    known = set(_guide_token_values(tmp_path))
    unknown = [
        f"{topic}: {{{{{token}}}}}"
        for topic in GUIDES
        for token in _GUIDE_TOKEN.findall(guide_text(topic))
        if token not in known
    ]
    assert not unknown, f"a guide holds a token tm does not render: {unknown}"


def test_the_rendered_tokens_cover_every_configured_number(tmp_path: Path) -> None:
    known = set(_guide_token_values(tmp_path))
    assert {
        "slots",
        "max_strong",
        "max_standard",
        "max_light",
        "wave_size",
        "verify_timeout",
        "verify_jobs",
        "verify_budget",
        "db.busy_timeout",
        "max_step_failures",
        "max_investigations",
        "max_merge_attempts",
        "max_fix_rounds.task",
        "max_fix_rounds.container",
        *(f"lease_ttl.{action}" for action in LEASE_TTL_DEFAULTS),
    } == known


@pytest.mark.parametrize("topic", GUIDES)
def test_a_guide_states_no_literal_beside_a_configured_key(topic: str) -> None:
    found = literal_beside_key(guide_text(topic))
    assert not found, f"guide {topic} holds a literal beside a configured key: {found}"


@pytest.mark.parametrize("path", OTHER_TEXTS, ids=lambda p: p.relative_to(REPO).as_posix())
def test_a_skill_command_or_prompt_states_no_configured_number(path: Path) -> None:
    found = literal_beside_key(path.read_text(encoding="utf-8"))
    assert not found, f"{path.relative_to(REPO)} holds a literal beside a configured key: {found}"


def test_the_detector_names_a_literal_beside_a_key() -> None:
    assert literal_beside_key("runs `verify_timeout` seconds, 600 unless set, and stops") == [
        ("verify_timeout", "seconds, 600 unless set, and stops")
    ]
    assert literal_beside_key("`max_step_failures` (3 unless set)") == [
        ("max_step_failures", "(3 unless set")
    ]
    assert literal_beside_key("`max_step_failures` ({{max_step_failures}})") == []


@pytest.mark.parametrize("topic", GUIDES)
def test_a_rendered_guide_holds_no_token(root: Path, topic: str) -> None:
    out = runner.invoke(app, ["guide", topic, "-C", str(root)]).output
    assert not _GUIDE_TOKEN.findall(out)


def test_a_key_set_in_the_estate_reads_back_in_the_guides(root: Path) -> None:
    for key, value in (
        ("verify_timeout", "250"),
        ("verify_jobs", "5"),
        ("verify_budget", "280"),
        ("max_step_failures", "9"),
        ("max_investigations", "4"),
        ("max_merge_attempts", "6"),
        ("max_fix_rounds.task", "5"),
        ("max_fix_rounds.container", "7"),
        ("dispatch.slots", "13"),
    ):
        assert runner.invoke(app, ["config", "set", key, value, "-C", str(root)]).exit_code == 0
    assert (
        runner.invoke(
            app, ["config", "set", "lease_ttl", '{"fix": 4242}', "-C", str(root)]
        ).exit_code
        == 0
    )

    def out(topic: str) -> str:
        return runner.invoke(app, ["guide", topic, "-C", str(root)]).output

    overview, merge, fix, dispatch = out("overview"), out("merge"), out("fix"), out("dispatch")
    assert "`verify_timeout` (250)" in overview
    assert "`verify_jobs` (5)" in overview
    assert "`verify_budget` (280)" in overview
    assert "`max_step_failures` (9)" in overview
    assert "`max_investigations` (4)" in overview
    assert "`max_merge_attempts` (6)" in overview
    assert "`max_fix_rounds.task` (5)" in overview
    assert "`max_fix_rounds.container` (7)" in overview
    assert "`verify_timeout` (250) seconds" in merge
    assert "lasts 4242 seconds" in fix
    assert "`dispatch.slots` (13)" in dispatch


def test_a_guide_prints_the_defaults_without_an_estate(tmp_path: Path) -> None:
    res = runner.invoke(app, ["guide", "implement", "-C", str(tmp_path)])
    assert res.exit_code == 0
    assert f"lasts {LEASE_TTL_DEFAULTS['implement']} seconds" in res.output
    assert not _GUIDE_TOKEN.findall(res.output)


def test_braces_in_the_addendum_print_as_written(root: Path) -> None:
    rule = root / "rule.md"
    rule.write_text("keep {{verify_timeout}} as is", encoding="utf-8")
    runner.invoke(
        app,
        [
            "guide",
            "add",
            "implement",
            "--file",
            str(rule),
            "--why",
            "w",
            "--by",
            "t",
            "-C",
            str(root),
        ],
    )
    out = runner.invoke(app, ["guide", "implement", "-C", str(root)]).output
    assert "keep {{verify_timeout}} as is" in out


def test_token_values_read_the_effective_config(root: Path) -> None:
    assert _guide_token_values(root)["max_step_failures"] == str(
        ConfigStore(root).effective()["max_step_failures"].value
    )


def test_every_guide_is_listed(tmp_path: Path) -> None:
    assert set(GUIDES) == set(_guide_topics())
    assert files("taskmanager").joinpath("guides").is_dir()


def test_a_brace_pair_that_is_no_token_prints_as_written(root: Path) -> None:
    assert _render_guide("keep {{nope}} and `{...}`", root) == "keep {{nope}} and `{...}`"
