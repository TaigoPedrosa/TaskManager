import hashlib
from pathlib import Path

import pytest
import yaml
from lifecycle_estate import add, attach_landing, section
from support.closing import closed_with_test
from test_after_land_hook import GATE
from test_gate_attribution import branch_with, open_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import JobState, Merge, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ConfigStore

runner = CliRunner()


def migrate(root: Path) -> tuple[int, str]:
    done = runner.invoke(app, ["db", "migrate", "-C", str(root)], env={"COLUMNS": "300"})
    return done.exit_code, " ".join(done.output.split())


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_migrate_renames_after_land_and_the_merge_job_runs_the_renamed_hook(
    estate: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "hook.ran"
    open_estate(estate, GATE, after_merge=f"touch {marker}").close()
    config = estate / ".taskmanager" / "config.yaml"
    config.write_text(config.read_text().replace("after_merge", "after_land"))
    stored = yaml.safe_load(config.read_text())
    assert "after_land" in stored["repos"]["api"]

    code, output = migrate(estate)

    assert code == 0, output
    assert "after_merge" in yaml.safe_load(config.read_text())["repos"]["api"]
    assert "after_land" not in yaml.safe_load(config.read_text())["repos"]["api"]
    assert yaml.safe_load(config.with_name("config.yaml.bak").read_text()) == stored
    claims = closed_with_test(Claims.open(estate, ConfigStore(estate).project()))
    landing = attach_landing(claims)
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "A", parent="P", merge=Merge.PARENT, status=Status.DONE)
    branch_with(claims.root / "api", "tm/P", {"feature.py": "x = 1\n"})
    started = claims.start("P", "merger", "s1")
    assert started.job is not None, started.reason

    assert landing.run(started.job) == JobState.SUCCEEDED

    assert marker.exists()
    assert "api: after_merge `touch" in section(claims, "P", "merge")


def test_a_config_that_is_not_a_mapping_is_refused_with_state_and_config_unchanged(
    estate: Path,
) -> None:
    open_estate(estate, GATE).close()
    config = estate / ".taskmanager" / "config.yaml"
    config.write_text("- after_land\n")
    database = estate / ".taskmanager" / "state.db"
    before = (sha256(config), sha256(database))

    code, output = migrate(estate)

    assert code != 0, output
    assert (sha256(config), sha256(database)) == before
    assert not config.with_name("config.yaml.bak").exists()


@pytest.mark.parametrize("text", ["repos: [", "a: b: c\n"])
def test_an_unreadable_config_is_refused_with_state_and_config_unchanged(
    estate: Path, text: str
) -> None:
    open_estate(estate, GATE).close()
    config = estate / ".taskmanager" / "config.yaml"
    config.write_text(text)
    database = estate / ".taskmanager" / "state.db"
    before = (sha256(config), sha256(database))

    code, output = migrate(estate)

    assert code != 0, output
    assert (sha256(config), sha256(database)) == before
