import re
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2] / "plugin"
COMMAND = PLUGIN / "commands" / "design.md"
SKILL = PLUGIN / "skills" / "design" / "SKILL.md"
SECTIONS = PLUGIN / "skills" / "design" / "references" / "design-sections.md"

STEPS = (
    "Start",
    "Explore",
    "Scale",
    "Ask",
    "Approaches",
    "Write the design",
    "Self-review",
    "Independent check",
    "Gate",
)
CITED = ("tm decision add", "tm decision list", "tm section set", "tm guide plan")

# The skill designs work in any stack, from any tracker: naming one product reads as the only one.
DENIED = (
    "Jira",
    "Linear",
    "Notion",
    "Confluence",
    "Asana",
    "Trello",
    "ClickUp",
    "YouTrack",
    "Azure DevOps",
    "GitHub",
    "GitLab",
    "Bitbucket",
    "Slack",
    "Python",
    "JavaScript",
    "TypeScript",
    "Java",
    "Kotlin",
    "Golang",
    "Rust",
    "Ruby",
    "pytest",
    "unittest",
    "jest",
    "vitest",
    "mocha",
    "JUnit",
    "RSpec",
    "go test",
    "cargo test",
    "pip",
    "npm",
    "pnpm",
    "yarn",
    "uv",
    "poetry",
    "maven",
    "gradle",
    "cargo",
    "bundler",
    "VS Code",
    "VSCode",
    "Vim",
    "Neovim",
    "Emacs",
    "IntelliJ",
    "PyCharm",
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _frontmatter(text: str) -> dict[str, str]:
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    assert match, "no frontmatter"
    pairs = (line.split(":", 1) for line in match.group(1).splitlines())
    return {key.strip(): value.strip() for key, value in pairs}


def _steps() -> list[str]:
    return re.findall(r"^## \d+\. (.+)$", _text(SKILL), re.MULTILINE)


def test_the_design_skill_names_every_step_and_its_gate() -> None:
    assert _steps() == list(STEPS)


def test_design_command_hands_the_call_to_the_design_skill() -> None:
    text = _text(COMMAND)
    assert _frontmatter(text).get("description")
    assert "`design` skill" in text
    assert "$ARGUMENTS" in text


def test_design_skill_is_named_design_and_triggers_on_a_spec_needing_a_design() -> None:
    head = _frontmatter(_text(SKILL))
    assert head.get("name") == "design"
    description = head.get("description", "").lower()
    for word in ("spec", "design", "decision", "plan"):
        assert word in description, description


@pytest.mark.parametrize("needle", CITED)
def test_design_skill_cites(needle: str) -> None:
    assert needle in _text(SKILL)


def test_design_skill_writes_the_design_into_the_spec_from_the_reference() -> None:
    text = _text(SKILL)
    assert "tm section set <spec-id>:design" in text
    assert "references/design-sections.md" in text


@pytest.mark.parametrize(
    "heading",
    [
        "Approach",
        "Components and contracts",
        "Data flow",
        "Failure handling",
        "Out of scope",
        "Test plan",
        "Architecture breakdown",
        "Assumptions",
        "Seams and contracts",
        "Prior issues",
        "Premises checked",
    ],
)
def test_design_sections_reference_holds_each_heading(heading: str) -> None:
    assert re.search(rf"^### {re.escape(heading)}$", _text(SECTIONS), re.MULTILINE)


@pytest.mark.parametrize("path", [COMMAND, SKILL, SECTIONS], ids=lambda p: p.name)
def test_design_text_names_no_tracker_language_test_runner_package_manager_or_editor(
    path: Path,
) -> None:
    text = _text(path)
    named = [w for w in DENIED if re.search(rf"\b{re.escape(w)}\b", text, re.IGNORECASE)]
    assert named == []
