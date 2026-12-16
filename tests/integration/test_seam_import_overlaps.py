import json
from collections.abc import Callable
from pathlib import Path

from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app

runner = CliRunner()


def _tm(root: Path, *args: str, stdin: str | None = None) -> str:
    result = runner.invoke(app, [*args, "-C", str(root)], input=stdin)
    assert result.exit_code == 0, result.output
    return result.stdout


def _spec(spec_id: str, merge_on: str | None, *tasks: tuple[str, str]) -> str:
    spec: dict[str, object] = {"id": spec_id, "title": spec_id}
    if merge_on:
        spec["frontmatter"] = {"merge_on": merge_on}
    return json.dumps(
        {
            "spec": spec,
            "plans": [
                {
                    "id": f"{spec_id}-P",
                    "title": f"{spec_id}-P",
                    "tasks": [
                        {
                            "id": t,
                            "title": t,
                            "target_repo": "core",
                            "frontmatter": {"declared_files": [f]},
                        }
                        for t, f in tasks
                    ],
                }
            ],
        }
    )


def _overlaps(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("overlap")]


def _snapshot(root: Path, into: Path) -> dict[str, bytes]:
    _tm(root, "export", str(into))
    return {
        str(p.relative_to(into)): p.read_bytes() for p in sorted(into.rglob("*")) if p.is_file()
    }


def _built(merge_on: str | None) -> Callable[[Path], None]:
    def build(root: Path) -> None:
        _tm(root, "import", stdin=_spec("A", merge_on, ("A1", "f"), ("A2", "g")))

    return build


def _started_a(tmp_path: Path, merge_on: str | None) -> Path:
    root = copied(
        f"seam-import-{(merge_on or 'main').replace('/', '-')}",
        _built(merge_on),
        tmp_path / "estate",
    )
    _tm(root, "task", "start", "A1", "--agent", "agent-a", "--session", "s")
    return root


def test_an_import_after_a_started_task_names_each_shared_file_and_the_landing_where_edits_meet(
    tmp_path: Path,
) -> None:
    estate = _started_a(tmp_path, None)

    out = _tm(estate, "import", stdin=_spec("B", None, ("B1", "f"), ("B2", "g")))

    assert _overlaps(out) == [
        "overlap: B1 with A (A1; core:f): their edits meet when A lands",
        "overlap: B2 with A (A2; core:g): their edits meet when A lands",
    ]


def test_an_import_prints_nothing_for_a_container_on_another_target(tmp_path: Path) -> None:
    estate = _started_a(tmp_path, "release/1.0")

    out = _tm(estate, "import", stdin=_spec("B", "release/2.0", ("B1", "f"), ("B2", "g")))

    assert _overlaps(out) == []


def test_a_dry_run_prints_the_same_lines_and_leaves_the_export_byte_identical(
    tmp_path: Path,
) -> None:
    estate = _started_a(tmp_path, None)
    document = _spec("B", None, ("B1", "f"), ("B2", "g"))
    before = _snapshot(estate, tmp_path / "before")

    dry = _tm(estate, "import", "--dry-run", stdin=document)

    assert _snapshot(estate, tmp_path / "after") == before
    real = _tm(estate, "import", stdin=document)
    assert _overlaps(dry) == _overlaps(real) != []
