"""A copy of the session's `tm init` estate behaves as a fresh `tm init` there."""

import shutil
from pathlib import Path

from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def _tm(root: Path, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(root)])
    assert result.exit_code == 0, result.output
    return result.output


def _made_here(tmp_path: Path) -> Path:
    root = tmp_path / "made"
    root.mkdir()
    _tm(root, "init")
    return root


def test_tm_root_prints_the_copys_path(fresh_estate: Path) -> None:
    assert _tm(fresh_estate, "root").strip() == str(fresh_estate)


def test_config_list_prints_what_a_fresh_init_prints(fresh_estate: Path, tmp_path: Path) -> None:
    made = _made_here(tmp_path)
    assert _tm(fresh_estate, "config", "list") == _tm(made, "config", "list")


def test_doctor_prints_what_a_fresh_init_prints(fresh_estate: Path, tmp_path: Path) -> None:
    made = _made_here(tmp_path)
    copy_out = _tm(fresh_estate, "doctor").replace(str(fresh_estate), "<root>")
    made_out = _tm(made, "doctor").replace(str(made), "<root>")
    assert copy_out == made_out


def test_a_write_to_one_copy_is_absent_from_the_next(
    fresh_estate: Path, fresh_estate_template: Path, tmp_path: Path
) -> None:
    _tm(fresh_estate, "spec", "add", "S", "--slug", "S1")
    other = tmp_path / "other"
    shutil.copytree(fresh_estate_template, other, symlinks=True)
    assert "S1" in _tm(fresh_estate, "spec", "list")
    assert "S1" not in _tm(other, "spec", "list")
    assert "S1" not in _tm(fresh_estate_template, "spec", "list")
