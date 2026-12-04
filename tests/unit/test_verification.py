import subprocess
from pathlib import Path

import pytest
from support.repos import copy_repo, git

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.verification import (
    RETIRED_VERIFICATIONS,
    VerificationEngine,
    VerificationResult,
    result_line,
    row_key,
)


def check(kind: VerificationType, target: str = "", pattern: str | None = None) -> NodeVerification:
    return NodeVerification(
        node_id="T1", verification_type=kind, target_path=target, expected_pattern=pattern
    )


def command(text: str) -> NodeVerification:
    return check(VerificationType.TEST_COMMAND, pattern=text)


def commit(repo: Path, rel_path: str, content: str = "x = 1\n") -> None:
    (repo / rel_path).write_text(content, encoding="utf-8")
    git(repo, "add", rel_path)
    git(repo, "commit", "-q", "-m", f"add {rel_path}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """`tmp_path/myrepo`, a clone whose `origin/main` holds `committed.py`."""
    clone = copy_repo(tmp_path / "origin.git", tmp_path / "myrepo")
    commit(clone, "committed.py")
    git(clone, "push", "-q", "origin", "HEAD:main")
    git(clone, "fetch", "-q", "origin")
    ConfigStore(tmp_path).set("repos.myrepo.push", "true")
    return clone


@pytest.mark.parametrize(
    ("kind", "on_disk", "passed", "message"),
    [
        (VerificationType.FILE_EXISTS, True, True, "File exists"),
        (VerificationType.FILE_EXISTS, False, False, "File f.py does not exist"),
        (VerificationType.FILE_ABSENT, False, True, "File absent"),
        (VerificationType.FILE_ABSENT, True, False, "File f.py still exists"),
    ],
)
def test_a_path_row_with_no_target_repo_reads_the_working_tree(
    tmp_path: Path, kind: VerificationType, on_disk: bool, passed: bool, message: str
) -> None:
    if on_disk:
        (tmp_path / "f.py").write_text("x = 1\n")

    result = VerificationEngine(tmp_path).verify_assertion(check(kind, "f.py"))

    assert (result.passed, result.message) == (passed, message)


@pytest.mark.parametrize(("code", "passed"), [(0, True), (3, False)])
def test_a_test_command_passes_on_exit_zero_and_says_why_it_failed_otherwise(
    tmp_path: Path, code: int, passed: bool
) -> None:
    result = VerificationEngine(tmp_path).verify_assertion(command(f"exit {code}"))

    assert result.passed is passed
    assert result.message == (
        "Test command passed" if passed else f"Test command failed with exit code {code}"
    )


def test_a_test_command_that_prints_reports_its_output(tmp_path: Path) -> None:
    result = VerificationEngine(tmp_path).verify_assertion(command("echo out; echo err >&2"))

    assert result.message == "out"


def test_a_row_with_no_command_fails(tmp_path: Path) -> None:
    result = VerificationEngine(tmp_path).verify_assertion(check(VerificationType.TEST_COMMAND))

    assert (result.passed, result.message) == (False, "No test command specified")


def test_a_path_row_reads_the_ref_and_never_the_working_tree(repo: Path, tmp_path: Path) -> None:
    (repo / "committed.py").unlink()
    (repo / "uncommitted.py").write_text("x = 1\n")
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "feature_only.py")
    engine = VerificationEngine(tmp_path)
    exists = VerificationType.FILE_EXISTS

    def read(target: str, ref: str | None = None) -> VerificationResult:
        return engine.verify_assertion(check(exists, target), target_repo="myrepo", ref=ref)

    on_main = read("committed.py")
    assert (on_main.passed, "origin/main" in on_main.message) == (True, True)
    assert read("uncommitted.py").passed is False
    assert read("feature_only.py").passed is False
    on_feature = read("feature_only.py", "feature")
    assert (on_feature.passed, "feature" in on_feature.message) == (True, True)
    assert read("myrepo/committed.py").passed is True


def test_file_absent_inverts_and_fails_closed_on_a_ref_that_does_not_resolve(
    repo: Path, tmp_path: Path
) -> None:
    engine = VerificationEngine(tmp_path)
    absent = VerificationType.FILE_ABSENT

    assert engine.verify_assertion(check(absent, "gone.py"), target_repo="myrepo").passed is True
    present = engine.verify_assertion(check(absent, "committed.py"), target_repo="myrepo")
    assert (present.passed, "still exists" in present.message) == (False, True)
    unresolved = engine.verify_assertion(
        check(absent, "committed.py"), target_repo="myrepo", ref="no-such-ref"
    )
    assert (unresolved.passed, "fails closed" in unresolved.message) == (False, True)


def test_a_failed_fetch_fails_closed(repo: Path, tmp_path: Path) -> None:
    git(repo, "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))

    result = VerificationEngine(tmp_path).verify_assertion(
        check(VerificationType.FILE_EXISTS, "committed.py"), target_repo="myrepo"
    )

    assert (result.passed, "fetch" in result.message) == (False, True)


def test_a_test_command_gets_the_ref_in_tm_verify_ref_and_the_parent_environment(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "feature_only.py")
    monkeypatch.setenv("TM_VERIFY_INHERIT_PROBE", "seen")
    engine = VerificationEngine(tmp_path)
    reads = command(
        'test "$TM_VERIFY_INHERIT_PROBE" = seen && '
        'git -C myrepo cat-file -e "$TM_VERIFY_REF:feature_only.py"'
    )

    assert engine.verify_assertion(reads, target_repo="myrepo", ref="main").passed is False
    assert engine.verify_assertion(reads, target_repo="myrepo", ref="feature").passed is True


def test_a_test_command_with_no_ref_sets_no_tm_verify_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TM_VERIFY_REF", raising=False)
    unset = command('test -z "${TM_VERIFY_REF+set}"')

    assert VerificationEngine(tmp_path).verify_assertion(unset).passed is True
    assert VerificationEngine(tmp_path).verify_assertion(unset, ref="feature").passed is False


@pytest.mark.parametrize("kind", sorted(RETIRED_VERIFICATIONS))
def test_a_retired_type_fails_naming_the_test_command_idiom(
    repo: Path, tmp_path: Path, kind: VerificationType
) -> None:
    ver = check(kind, "myrepo/committed.py", "committed_symbol")
    engine = VerificationEngine(tmp_path)

    at_ref = engine.verify_assertion(ver, target_repo="myrepo")
    in_tree = engine.verify_assertion(ver)

    assert at_ref.passed is in_tree.passed is False
    assert at_ref.message == in_tree.message
    assert '"${TM_VERIFY_REF:-origin/main}"' in at_ref.message


def test_a_test_command_past_its_timeout_fails_as_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = subprocess.Popen.communicate

    def communicate(
        self: subprocess.Popen[str], input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        if timeout is None:
            return real(self, input)
        raise subprocess.TimeoutExpired(self.args, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)

    result = VerificationEngine(tmp_path).verify_assertion(command("sleep 30"), timeout=7)

    assert (result.passed, result.timed_out) == (False, True)
    assert result.message == "Test command timed out after 7s"


def test_a_result_line_names_its_seconds_or_that_it_was_cached() -> None:
    kind = VerificationType.TEST_COMMAND
    ran = VerificationResult(None, "row", kind, True, "ok", seconds=4.24)
    cached = VerificationResult(None, "row", kind, True, "ok", seconds=4.24, cached=True)
    untimed = VerificationResult(None, "row", kind, False, "no")

    assert result_line(ran) == "PASS test_command row (4.2 s): ok"
    assert result_line(cached) == "PASS test_command row (cached, 4.2 s): ok"
    assert result_line(untimed) == "FAIL test_command row: no"


def test_two_rows_share_a_key_only_when_every_part_of_them_is_equal() -> None:
    kind = VerificationType.CODEGRAPH_QUERY
    base = NodeVerification(
        node_id="A", verification_type=kind, target_path="q", expected_pattern="x"
    )

    assert row_key(base) == row_key(base.model_copy(update={"node_id": "B", "id": 9}))
    for change in (
        {"target_path": "r"},
        {"expected_pattern": "y"},
        {"codegraph_query_json": '{"kind": "function"}'},
        {"verification_type": VerificationType.TEST_COMMAND},
    ):
        assert row_key(base) != row_key(base.model_copy(update=change))


def test_a_default_branch_that_cannot_be_fetched_for_a_branch_nothing_created_fails_closed(
    repo: Path, tmp_path: Path
) -> None:
    git(repo, "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))

    result = VerificationEngine(tmp_path).verify_assertion(
        check(VerificationType.FILE_EXISTS, "committed.py"),
        target_repo="myrepo",
        branch="feature/not-created",
    )

    assert (result.passed, "fetch" in result.message) == (False, True)


def test_a_pass_is_recorded_only_into_a_cache_the_engine_has(tmp_path: Path) -> None:
    done = VerificationEngine(tmp_path).verify_all([command("true")], ref="HEAD")

    assert [r.passed for r in done] == [True]
