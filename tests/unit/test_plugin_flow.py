from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugin"
GUIDES = ROOT / "src" / "taskmanager" / "guides"

FOREIGN = ("superpowers", "brainstorming", "writing-plans")


def test_no_guide_or_plugin_file_names_another_plugin() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}: {word}"
        for base in (PLUGIN, GUIDES)
        for path in sorted(base.rglob("*"))
        if path.is_file()
        for word in FOREIGN
        if word in path.read_text().lower()
    ]
    assert not offenders, offenders
