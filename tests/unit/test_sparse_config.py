import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.config import ConfigStore

runner = CliRunner()


def tm(root: Path, *args: str) -> tuple[int, str]:
    res = runner.invoke(app, [*args, "-C", str(root)])
    return res.exit_code, res.output


@pytest.mark.parametrize(
    ("key", "value", "stored"),
    [
        ("repos.dados.sparse", '["cobertura/{alvo}"]', ["cobertura/{alvo}"]),
        ("repos.dados.sparse", '[schema, "cobertura/{alvo}"]', ["schema", "cobertura/{alvo}"]),
        ("repos...sparse", "[src, tests]", ["src", "tests"]),
    ],
)
def test_config_set_stores_a_sparse_list_and_get_reads_it_back(
    estate: Path, key: str, value: str, stored: list[str]
) -> None:
    assert tm(estate, "config", "set", key, value)[0] == 0

    code, out = tm(estate, "config", "get", key)

    assert code == 0
    assert all(entry in out for entry in stored)
    repo = key.removeprefix("repos.").removesuffix(".sparse")
    assert ConfigStore(estate).resolve(key).value == stored
    assert ConfigStore(estate).read()["repos"][repo]["sparse"] == stored


@pytest.mark.parametrize(
    ("value", "said"),
    [
        ("[]", "at least 1 item"),
        ('["/x"]', "'/x' is not a cone directory: "),
        ('["a/*"]', "'a/*' is not a cone directory: "),
        ('["../x"]', "'../x' is not a cone directory: "),
        ('["a//b"]', "'a//b' is not a cone directory: "),
        ('["!x"]', "'!x' is not a cone directory: "),
        ('["a b"]', "'a b' is not a cone directory: "),
        ('["a/{alvo"]', "'a/{alvo' is not a cone directory: "),
        ('["a/{}"]', "'a/{}' is not a cone directory: "),
        ("cobertura", "valid list"),
    ],
)
def test_config_set_refuses_an_entry_that_is_not_a_cone_directory(
    estate: Path, value: str, said: str
) -> None:
    assert tm(estate, "config", "set", "repos.dados.sparse", '["keep"]')[0] == 0
    path = ConfigStore(estate).path
    before = path.read_bytes()

    code, out = tm(estate, "config", "set", "repos.dados.sparse", value)

    assert code != 0
    assert said in out
    assert path.read_bytes() == before


def test_config_unset_sparse_leaves_the_repository_without_the_key(estate: Path) -> None:
    tm(estate, "config", "set", "repos.dados.sparse", '["a"]')
    tm(estate, "config", "set", "repos.dados.push", "true")

    assert tm(estate, "config", "unset", "repos.dados.sparse")[0] == 0

    assert ConfigStore(estate).read()["repos"]["dados"] == {"push": True}
    assert ConfigStore(estate).resolve("repos.dados.sparse").value is None


def test_an_export_restores_the_sparse_key(
    estate: Path, estate_template: Path, tmp_path: Path
) -> None:
    tm(estate, "config", "set", "repos.dados.sparse", '["cobertura/{alvo}"]')
    export, other = tmp_path / "export", tmp_path / "other"
    shutil.copytree(estate_template, other, symlinks=True)
    assert tm(estate, "export", str(export))[0] == 0

    assert tm(other, "restore", str(export))[0] == 0

    assert ConfigStore(other).read()["repos"]["dados"]["sparse"] == ["cobertura/{alvo}"]
