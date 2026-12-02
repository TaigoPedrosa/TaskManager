"""CI tags the packaged version on the `main` commit every job passed, and a tag push starts no run."""

from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]


def workflow() -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(
        (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    return loaded


def test_a_push_runs_ci_for_branches_only() -> None:
    # YAML 1.1 reads the bare key `on` as True.
    assert workflow()[True]["push"] == {"branches": ["**"]}


def test_the_release_job_tags_only_after_every_other_job_passes_on_a_push_to_main() -> None:
    jobs = workflow()["jobs"]
    release = jobs["release"]

    assert sorted(release["needs"]) == sorted(set(jobs) - {"release"})
    assert release["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    assert release["permissions"] == {"contents": "write"}


def test_the_release_job_tags_the_packaged_version_once() -> None:
    script = workflow()["jobs"]["release"]["steps"][-1]["run"]

    assert "s/^version = " in script and "pyproject.toml" in script
    assert 'git ls-remote --exit-code --tags origin "refs/tags/v$version"' in script
    assert 'git tag -a "v$version" -m "tm $version" "$GITHUB_SHA"' in script
    assert 'git push origin "v$version"' in script
