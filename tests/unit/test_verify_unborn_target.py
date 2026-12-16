"""`tm verify run` with no `--ref` reads where the chain lands; a target the first landing has not
created yet reads as the repository's default branch."""

from pathlib import Path

import pytest
from lifecycle_estate import add, commit, git, on_branch, push_main
from template_claims import claims_on

from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ProjectConfig, RepoConfig

TARGET = "feature/notify"


def command(node: str, text: str) -> NodeVerification:
    return NodeVerification(
        node_id=node,
        verification_type=VerificationType.TEST_COMMAND,
        target_path=text,
        expected_pattern=text,
    )


def build(root: Path, remote: str | None = "origin") -> Claims:
    claims = claims_on(
        root, config=ProjectConfig(repos={"api": RepoConfig(push=True, remote=remote)})
    )
    add(claims, "S", NodeKind.SPEC)
    add(claims, "T1", parent="S", checks=False)
    claims.ops.update_node("S", frontmatter_set={"merge_on": TARGET})
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1", verification_type=VerificationType.FILE_EXISTS, target_path="api/f.py"
        )
    )
    claims.nodes.add_verification(command("T1", 'echo "$TM_VERIFY_REF"'))
    return claims


def messages(claims: Claims, node: str = "T1") -> tuple[bool, list[str]]:
    passed, results = claims.ops.run_verifications(node)
    return passed, [r.message for r in results]


def lose_remote(claims: Claims) -> Path:
    api = claims.root / "api"
    git(api, "remote", "remove", "origin")
    return api


def test_a_target_not_on_the_remote_yet_reads_the_default_branch(estate: Path) -> None:
    claims = build(estate)

    passed, found = messages(claims)
    assert not passed
    assert found[0] == "File api/f.py does not exist (git ref origin/main in api)"

    push_main(claims.root / "api", "f.py", "x\n")

    assert messages(claims) == (
        True,
        ["File exists (git ref origin/main in api)", "origin/main"],
    )


def test_a_target_on_the_remote_is_read_as_itself(estate: Path) -> None:
    claims = build(estate)
    api = claims.root / "api"
    on_branch(api, TARGET, "f.py", "x\n")
    git(api, "push", "-q", "origin", f"{TARGET}:{TARGET}")
    git(api, "update-ref", "-d", f"refs/remotes/origin/{TARGET}")

    assert messages(claims) == (
        True,
        [f"File exists (git ref origin/{TARGET} in api)", f"origin/{TARGET}"],
    )


@pytest.mark.parametrize("target", [TARGET, "main"], ids=["unborn", "the-default-branch"])
def test_with_no_remote_a_target_reads_the_local_default_branch(estate: Path, target: str) -> None:
    claims = build(estate, remote=None)
    claims.ops.update_node("S", frontmatter_set={"merge_on": target})
    commit(lose_remote(claims), "f.py", "x\n", "f")

    assert messages(claims) == (True, ["File exists (git ref main in api)", "main"])


@pytest.mark.parametrize("configured", [None, "origin"], ids=["remote-null", "origin-missing"])
def test_with_no_remote_a_task_is_read_on_its_own_branch_once_it_has_one(
    estate: Path, configured: str | None
) -> None:
    claims = build(estate, remote=configured)
    on_branch(lose_remote(claims), "tm/T1", "f.py", "x\n", base="main")

    assert messages(claims) == (True, ["File exists (git ref tm/T1 in api)", "tm/T1"])


def test_with_a_remote_a_task_is_read_on_its_own_branch_until_it_lands(estate: Path) -> None:
    claims = build(estate)
    api = claims.root / "api"
    on_branch(api, "tm/T1", "f.py", "x\n")

    assert messages(claims) == (True, ["File exists (git ref tm/T1 in api)", "tm/T1"])

    git(api, "push", "-q", "origin", f"tm/T1:{TARGET}")
    git(api, "fetch", "-q", "origin")
    passed, results = claims.ops.run_verifications("T1")

    assert passed
    assert results[0].message == f"File exists (git ref origin/{TARGET} in api)"
    assert results[1].cached


def test_a_ref_asked_for_is_read_whatever_the_remote(estate: Path) -> None:
    claims = build(estate)
    on_branch(claims.root / "api", "tm/T1", "f.py", "x\n")

    passed, results = claims.ops.run_verifications("T1", ref="tm/T1")

    assert passed
    assert [r.message for r in results] == ["File exists (git ref tm/T1 in api)", "tm/T1"]


def test_a_landing_ref_that_does_not_resolve_is_named_with_the_own_branch_tried(
    estate: Path,
) -> None:
    claims = claims_on(
        estate, config=ProjectConfig(repos={"api": RepoConfig(push=True, default_branch="trunk")})
    )
    add(claims, "T1", checks=False)
    claims.nodes.add_verification(
        command("T1", 'git -C api rev-parse --verify --quiet "$TM_VERIFY_REF"')
    )

    passed, found = messages(claims)

    assert not passed
    assert found == [
        (
            "Test command failed with exit code 1; no ref to read T1 at in api: neither tm/T1 "
            "nor origin/trunk resolves, so name one with --ref"
        )
    ]
    _, asked = claims.ops.run_verifications("T1", ref="nowhere")
    assert [r.message for r in asked] == ["Test command failed with exit code 1"]

    on_branch(claims.root / "api", "tm/T1", "f.py", "x\n")

    assert messages(claims) == (True, [git(claims.root / "api", "rev-parse", "tm/T1")])


def test_with_no_remote_a_plan_s_command_reads_the_plan_s_own_branch(estate: Path) -> None:
    claims = build(estate, remote=None)
    api = lose_remote(claims)
    add(claims, "P", NodeKind.PLAN, parent="S")
    claims.nodes.add_verification(command("P", 'echo "$TM_VERIFY_REF"'))
    add(claims, "T2", parent="P")
    on_branch(api, "tm/P", "g.py", "x\n", base="main")

    assert messages(claims, "P") == (True, ["tm/P", "File absent (git ref main in api)"])


def test_a_plan_with_no_repository_yet_still_runs_its_commands(estate: Path) -> None:
    claims = build(estate, remote=None)
    add(claims, "P", NodeKind.PLAN, parent="S")
    for text in ("true", "false"):
        claims.nodes.add_verification(command("P", text))

    assert messages(claims, "P") == (
        False,
        [
            "Test command passed",
            (
                "Test command failed with exit code 1; no ref to read P at in .: neither tm/P "
                "nor main resolves, so name one with --ref"
            ),
        ],
    )


def test_a_plan_with_no_task_yet_reads_the_repository_it_names(estate: Path) -> None:
    claims = build(estate, remote=None)
    api = lose_remote(claims)
    add(claims, "P", NodeKind.PLAN, parent="S")
    claims.ops.update_node("P", repo="api")
    claims.nodes.add_verification(
        NodeVerification(
            node_id="P", verification_type=VerificationType.FILE_EXISTS, target_path="api/g.py"
        )
    )
    on_branch(api, "tm/P", "g.py", "x\n", base="main")

    assert messages(claims, "P") == (True, ["File exists (git ref tm/P in api)"])
