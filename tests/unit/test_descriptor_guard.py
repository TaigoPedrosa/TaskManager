import sys
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

TESTS = Path(__file__).resolve().parents[1]


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("PYTHONPATH", f"{TESTS}:{sys.path[0]}")
    monkeypatch.setenv("TM_SEED_CACHE", str(tmp_path / "seed-cache"))

    def run(source: str, conftest: str = "") -> pytest.RunResult:
        if conftest:
            pytester.makeconftest(conftest)
        pytester.makepyfile(source)
        return pytester.runpytest_subprocess("-p", "support.descriptors", "-p", "no:cacheprovider")

    return run


def test_a_connection_left_open_under_tmp_path_errors_the_test_naming_its_file(inner) -> None:
    result = inner(
        """
        import sqlite3

        def test_leaks(tmp_path):
            global conn
            conn = sqlite3.connect(tmp_path / "state.db")

        def test_after():
            conn.close()
        """
    )

    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(
        ["*ERROR at teardown of test_leaks*", "*descriptors left open:*", "*fd *: */state.db"]
    )


def test_a_closed_connection_passes(inner) -> None:
    result = inner(
        """
        import sqlite3

        def test_closes(tmp_path):
            sqlite3.connect(tmp_path / "state.db").close()
        """
    )

    result.assert_outcomes(passed=1)


def test_a_descriptor_opened_before_setup_and_still_open_after_it_passes(inner) -> None:
    result = inner(
        """
        import pytest

        handle = open(__file__)

        def test_uses_it(tmp_path):
            assert not handle.closed
        """
    )

    result.assert_outcomes(passed=1)


def test_a_module_fixture_leaving_a_connection_under_the_base_temp_errors_the_last_test(
    inner,
) -> None:
    result = inner(
        """
        import sqlite3
        import pytest

        @pytest.fixture(scope="module")
        def leaked(tmp_path_factory):
            yield sqlite3.connect(tmp_path_factory.mktemp("shared") / "audit.db")

        def test_one(leaked):
            pass

        def test_two(leaked):
            pass
        """
    )

    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(["*ERROR at teardown of test_two*", "*/shared0/audit.db"])


def test_a_session_fixture_leaving_a_pipe_errors_the_last_test_naming_the_pipe(inner) -> None:
    result = inner(
        """
        import os
        import pytest

        @pytest.fixture(scope="session")
        def pipe():
            yield os.pipe()

        def test_one(pipe):
            pass
        """
    )

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*fd *: pipe:*"])


def test_a_connection_left_open_under_a_seed_directory_errors_the_last_test(
    inner, tmp_path: Path
) -> None:
    result = inner(
        """
        import sqlite3
        from support.seeds import cache_root

        def test_leaks():
            global conn
            where = cache_root() / "abc" / "full"
            where.mkdir(parents=True)
            conn = sqlite3.connect(where / "cache.db")
        """
    )

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*/seed-cache/abc/full/cache.db"])


def test_a_connection_left_open_under_a_scratch_seed_directory_errors_the_last_test(inner) -> None:
    result = inner(
        """
        import sqlite3
        import tempfile
        from pathlib import Path
        from support.seeds import SCRATCH_PREFIX

        def test_leaks():
            global conn
            where = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX))
            conn = sqlite3.connect(where / "archive.db")
        """
    )

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*archive.db"])


def test_nothing_errors_where_proc_self_fd_is_absent(inner) -> None:
    result = inner(
        """
        import sqlite3

        def test_leaks(tmp_path):
            global conn
            conn = sqlite3.connect(tmp_path / "state.db")
        """,
        conftest="""
        from pathlib import Path
        import support.descriptors

        support.descriptors.FD_DIR = Path("/nonexistent/fd")
        """,
    )

    result.assert_outcomes(passed=1)
