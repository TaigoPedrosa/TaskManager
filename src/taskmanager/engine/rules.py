from pathlib import Path, PurePosixPath

import yaml


def _scope(text: str) -> list[str]:
    """The globs in a rule file's `paths:` frontmatter; none means the file applies everywhere."""
    if not text.startswith("---\n"):
        return []
    head, closed, _ = text[4:].partition("\n---")
    if not closed:
        return []
    try:
        meta = yaml.safe_load(head)
    except yaml.YAMLError:
        return []
    paths = meta.get("paths") if isinstance(meta, dict) else None
    if isinstance(paths, str):
        return [paths]
    if isinstance(paths, list):
        return [str(p) for p in paths]
    return []


def matching_rules(directory: Path, declared: list[str]) -> list[Path]:
    """The Markdown files under `directory` that apply to `declared`: those with a `paths:` glob
    one of the files matches, and those with no `paths:` at all."""
    found = []
    for path in sorted(directory.rglob("*.md")):
        globs = _scope(path.read_text(encoding="utf-8"))
        if not globs or any(PurePosixPath(f).full_match(g) for f in declared for g in globs):
            found.append(path)
    return found
