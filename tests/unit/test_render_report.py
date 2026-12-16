from pathlib import Path

import pytest
from claims_estate import copy_estate, seal
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import NodeSection, Note
from taskmanager.core.status import Status
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.operations import Operations

runner = CliRunner()
TASK = "S-P-t"


def tm(*args: str) -> str:
    res = runner.invoke(app, list(args))
    assert res.exit_code == 0, res.output
    return res.output


@pytest.fixture(scope="module")
def root_template(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return seeded(copy_estate(estate_template, tmp_path_factory.mktemp("report")))


@pytest.fixture
def root(root_template: Path, tmp_path: Path) -> Path:
    return copy_estate(root_template, tmp_path)


def seeded(root: Path) -> Path:
    ops = closed_with_test(create_container(root)).get(Operations)
    ops.add_task("t", ops.add_plan("plan", ops.add_spec("spec", slug="S"), slug="P"), slug="t")
    for ordinal, (key, content) in enumerate(
        [("acceptance", "the acceptance line"), ("report", "the implementer's report")], 1
    ):
        ops.node_repo.save_section(
            NodeSection(
                node_id=TASK,
                section_key=key,
                ordinal=ordinal,
                header=f"## {key.title()}",
                content=content,
            )
        )
    ops.node_repo.add_note(Note(node_id=TASK, text="the implementer's note"))
    seal(root)
    return root


NOTES = "### Notes\n- the implementer's note\n"


def brief(root: Path, status: Status, claimed_from: Status) -> str:
    repo = closed_with_test(create_container(root)).get(NodeRepository)
    node = repo.get_node(TASK)
    assert node is not None
    repo.save_node(node.model_copy(update={"status": status, "claimed_from": claimed_from}))
    return tm("render", TASK, "--view", "subagent", "-C", str(root))


@pytest.mark.parametrize(
    ("status", "claimed_from"),
    [(Status.REVIEWING, Status.IMPLEMENTED), (Status.FIXING, Status.REVIEWED)],
)
def test_the_brief_keeps_the_report_and_notes(
    root: Path, status: Status, claimed_from: Status
) -> None:
    out = brief(root, status, claimed_from)
    assert "the acceptance line" in out
    assert "the implementer's report" in out
    assert NOTES in out
    assert "### Checks" not in out


def test_full_view_of_a_review_keeps_the_report(root: Path) -> None:
    brief(root, Status.REVIEWING, Status.IMPLEMENTED)
    out = tm("render", TASK, "--view", "full", "-C", str(root))
    assert "the implementer's report" in out
    assert NOTES in out
    assert "### Checks" not in out
