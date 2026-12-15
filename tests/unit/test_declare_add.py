from pathlib import Path

import pytest
from lifecycle_estate import add, gated, stored
from support.proofs import seeded_check
from template_claims import claims_on
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError

runner = CliRunner()
# The lock the path of T1's seeded check takes beside its declared files.
SEEDED = f"api:{seeded_check('T1').target_path}"


def tm(estate: Path, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    # Rich wraps a long refusal at the terminal width.
    return result.exit_code, " ".join(result.output.split())


def declare(
    estate: Path, token: str, *paths: str, node: str = "T1", agent: str = "agent"
) -> tuple[int, str]:
    flags = [arg for path in paths for arg in ("--add", path)]
    return tm(estate, "task", "declare", node, *flags, "--agent", agent, "--token", token)


def locked(claims: Claims, node: str) -> set[str]:
    return {lock.file_path for lock in claims.runtime.list_locks() if lock.task_id == node}


def declared(claims: Claims, node: str) -> list[str]:
    return stored(claims, node).frontmatter["declared_files"]


def started(estate: Path) -> tuple[Claims, str]:
    claims = claims_on(estate, config=gated("api", "web"))
    add(claims, "T1", files=["src/a.py"])
    return claims, claims.start("T1", "agent", "s1").token


def test_add_declares_and_locks_each_path_under_the_claim(estate: Path) -> None:
    claims, token = started(estate)

    code, output = declare(estate, token, "src/b.py", "src/c.py")

    assert code == 0, output
    assert declared(claims, "T1") == ["src/a.py", "src/b.py", "src/c.py"]
    assert locked(claims, "T1") == {SEEDED, "api:src/a.py", "api:src/b.py", "api:src/c.py"}


def test_add_of_a_path_already_declared_changes_nothing_twice(estate: Path) -> None:
    claims, token = started(estate)

    assert declare(estate, token, "src/b.py", "src/b.py", "src/a.py")[0] == 0
    assert declare(estate, token, "src/b.py")[0] == 0

    assert declared(claims, "T1") == ["src/a.py", "src/b.py"]


@pytest.mark.parametrize(
    "holder",
    [
        {"status": Status.IMPLEMENTING, "claimed_from": Status.READY},
        {"status": Status.IMPLEMENTED},
        {"status": Status.REVIEWED, "outcome": Outcome.APPROVE},
        {"status": Status.FIXED, "fix_for": Outcome.REJECT},
        {"status": Status.FAILED},
    ],
)
def test_add_refuses_a_path_a_started_unlanded_task_declares_and_names_it(
    estate: Path, holder: dict[str, Status | Outcome]
) -> None:
    claims, token = started(estate)
    add(claims, "T2", files=["src/b.py"], **holder)

    code, output = declare(estate, token, "src/c.py", "src/b.py")

    assert code == 1
    assert "api:src/b.py (exclusive) conflicts with T2's api:src/b.py (exclusive)" in output
    assert declared(claims, "T1") == ["src/a.py"]
    assert locked(claims, "T1") == {SEEDED, "api:src/a.py"}


def test_add_refuses_a_directory_holding_a_path_a_started_unlanded_task_declares(
    estate: Path,
) -> None:
    claims, token = started(estate)
    add(claims, "T2", files=["src/dir/b.py"], status=Status.IMPLEMENTED)

    code, output = declare(estate, token, "src/dir")

    assert code == 1
    assert "api:src/dir (exclusive) conflicts with T2's api:src/dir/b.py (exclusive)" in output
    assert declared(claims, "T1") == ["src/a.py"]


def test_add_refuses_a_path_a_task_holding_a_live_claim_declares(estate: Path) -> None:
    claims, token = started(estate)
    add(claims, "T2", files=["src/b.py"])
    claims.start("T2", "other", "s1")

    code, output = declare(estate, token, "src/b.py")

    assert code == 1
    assert "api:src/b.py (exclusive) conflicts with T2's api:src/b.py (exclusive)" in output
    assert locked(claims, "T1") == {SEEDED, "api:src/a.py"}


@pytest.mark.parametrize(
    ("repo", "kind", "status"),
    [
        ("api", NodeKind.TASK, Status.READY),
        ("api", NodeKind.TASK, Status.LANDED),
        ("api", NodeKind.TASK, Status.COMPLETED),
        ("api", NodeKind.TASK, Status.ABANDONED),
        ("web", NodeKind.TASK, Status.IMPLEMENTED),
        ("api", NodeKind.PLAN, Status.IMPLEMENTED),
    ],
)
def test_add_takes_a_path_only_declared_by_a_node_that_holds_nothing(
    estate: Path, repo: str, kind: NodeKind, status: Status
) -> None:
    claims, token = started(estate)
    add(claims, "P1", NodeKind.PLAN, status=Status.READY)
    add(claims, "T2", kind, repo=repo, files=["src/b.py"], status=status)

    code, output = declare(estate, token, "src/b.py")

    assert code == 0, output
    assert "api:src/b.py" in locked(claims, "T1")


def test_add_refuses_a_step_that_is_not_an_implement_or_fix_under_the_agents_lease(
    estate: Path,
) -> None:
    claims, token = started(estate)
    add(claims, "T3", files=["src/z.py"])

    wrong_token = declare(estate, "0" * 32, "src/b.py")
    wrong_agent = declare(estate, token, "src/b.py", agent="someone")
    not_started = declare(estate, token, "src/b.py", node="T3")

    assert [code for code, _ in (wrong_token, wrong_agent, not_started)] == [1, 1, 1]
    assert declared(claims, "T1") == ["src/a.py"]
    assert declared(claims, "T3") == ["src/z.py"]


def test_add_with_no_path_is_refused(estate: Path) -> None:
    claims, token = started(estate)

    code, output = declare(estate, token, " ")

    assert code == 1
    assert "at least one path" in output
    assert declared(claims, "T1") == ["src/a.py"]


def test_add_of_a_key_the_grammar_does_not_read_is_refused_and_declares_nothing(
    estate: Path,
) -> None:
    claims, token = started(estate)

    code, output = declare(estate, token, "src/b.py", "/abs/c.py")

    assert code == 1
    assert "lock key '/abs/c.py' is refused: the path is absolute; tm accepts" in output
    assert declared(claims, "T1") == ["src/a.py"]
    assert locked(claims, "T1") == {SEEDED, "api:src/a.py"}


def test_add_of_an_unknown_task_is_refused(estate: Path) -> None:
    claims, _ = started(estate)

    with pytest.raises(OperationError, match="not found"):
        claims.ops.declare_files("NOPE", ["src/b.py"])


def test_add_takes_a_path_a_started_task_does_not_declare(estate: Path) -> None:
    claims, token = started(estate)
    add(claims, "T2", files=["src/other.py"], status=Status.IMPLEMENTED)

    code, output = declare(estate, token, "src/b.py")

    assert code == 0, output
    assert declared(claims, "T1") == ["src/a.py", "src/b.py"]
