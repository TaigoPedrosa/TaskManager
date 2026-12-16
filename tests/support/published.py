"""Files committed to a clone's main and pushed, so a key an import or a claim locates in them
names something at the branch's head."""

from pathlib import Path

from support.repos import git


def publish(clone: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = clone / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "files")
    git(clone, "push", "-q", "origin", "HEAD:main")
    git(clone, "fetch", "-q", "origin")
