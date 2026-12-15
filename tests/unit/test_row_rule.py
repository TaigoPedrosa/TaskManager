import json
import sqlite3
from contextlib import closing
from importlib.resources import files
from pathlib import Path

import pytest
from click.testing import Result
from support.closing import closed_with_test
from support.repos import copy_repo
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.graph_reader import read_graph
from taskmanager.engine.rows import broken_rule, refused_rows, row_refusal

runner = CliRunner()
DECLARED = ["tests/unit/test_a.py", "tests/web/b.test.mjs", "src/a.py"]
CHECKOUT = (
    'd=$(mktemp -d) && trap \'rm -rf "$d"\' EXIT && git -C . archive "${TM_VERIFY_REF:-HEAD}" '
    '| tar -x -C "$d" && cd "$d" && '
)


@pytest.mark.parametrize(
    ("command", "rule", "token"),
    [
        ("echo $(date)", "holds a command substitution other than $(mktemp -d)", "$(date)"),
        ("echo `date`", "holds a command substitution other than $(mktemp -d)", "`"),
        ("systemd-run --scope pytest tests/unit/test_a.py", "wraps itself in systemd-run", None),
        ("timeout 60 uv run pytest tests/unit/test_a.py", "sets its own timeout", "timeout 60"),
        ("cd x && timeout -k 5 1m true", "sets its own timeout", "timeout 1m"),
        ("uv run pytest -n 4 tests/unit/test_a.py", "runs tests in parallel", "-n"),
        ("uv run pytest -n4 tests/unit/test_a.py", "runs tests in parallel", "-n4"),
        ("uv run pytest -nauto tests/unit/test_a.py", "runs tests in parallel", "-nauto"),
        ("python -m pytest --dist loadgroup tests/unit/test_a.py", "runs tests in parallel", None),
        (
            "node --test --test-concurrency=4 tests/web/b.test.mjs",
            "runs tests in parallel",
            "--test-concurrency=4",
        ),
        (
            "node --test --test-concurrency 2 tests/web/b.test.mjs",
            "runs tests in parallel",
            "--test-concurrency",
        ),
        (
            "uv run pytest tests/unit/test_other.py",
            "names a test path outside its task's declared_files",
            "tests/unit/test_other.py",
        ),
        (
            "node --test web/other.test.mjs",
            "names a test path outside its task's declared_files",
            "web/other.test.mjs",
        ),
        ("uv run pytest tests/unit", "names a directory or glob of test paths", "tests/unit"),
        (
            "uv run pytest tests/unit/test_*.py",
            "names a directory or glob of test paths",
            "tests/unit/test_*.py",
        ),
        (
            "node --test 'tests/**/*.test.mjs'",
            "names a directory or glob of test paths",
            "tests/**/*.test.mjs",
        ),
    ],
)
def test_each_broken_rule_names_itself_and_its_token(
    command: str, rule: str, token: str | None
) -> None:
    found = broken_rule(command, DECLARED)

    assert found is not None
    assert found.rule == rule
    assert token is None or found.token == token


@pytest.mark.parametrize(
    "command",
    [
        CHECKOUT + "uv run pytest -p no:xdist -q tests/unit/test_a.py",
        CHECKOUT + "uv run pytest tests/unit/test_other.py::test_one",
        CHECKOUT + "uv run pytest -k fast tests/unit/test_other.py",
        CHECKOUT + "node --test --test-concurrency=1 tests/web/b.test.mjs",
        CHECKOUT + "uv run pytest tests/unit/test_a.py | tail -n 40",
        CHECKOUT + "uv run pytest tests/unit/test_a.py && sed -n 1,5p out.txt",
        "git -C . grep -qE 'def f' \"${TM_VERIFY_REF:-origin/main}\" -- src/a.py",
        "true",
    ],
)
def test_a_row_that_keeps_the_rule_is_accepted(command: str) -> None:
    assert broken_rule(command, DECLARED) is None


SUBSTITUTION = "holds a command substitution other than $(mktemp -d)"
SENADO_BODY = (
    "import sys\n"
    "from pathlib import Path\n"
    "saida, esperado = sys.argv[1:]\n"
    "# a `crase` e $(date) ficam no texto\n"
    "for caminho in Path(saida).read_text().split():\n"
    "    if caminho not in esperado:\n"
    '        sys.exit(f"tests/test_plugin.py sem linha para {caminho}: {esperado}")\n'
)
SENADO_TAIL = ") && uv run pytest -p no:xdist -q tests/unit/test_a.py"


def senado(operator: str, body: str = SENADO_BODY, terminator: str = "PY") -> str:
    return (
        CHECKOUT
        + 'w=$(mktemp -d) && s=x && (python3 -I - "$w/saida" "$s" '
        + f"{operator}\n{body}{terminator}\n{SENADO_TAIL}"
    )


@pytest.mark.parametrize(
    "command",
    [
        senado("<<'PY'"),
        senado(
            "<<-'PY'",
            "".join(f"\t{line}\n" for line in SENADO_BODY.splitlines()),
            "\t\tPY",
        ),
        senado("<<'PY' 3<<\"DOIS\"", SENADO_BODY + "PY\n" + SENADO_BODY, "DOIS"),
        CHECKOUT + "uv run pytest -q tests/unit/test_a.py && python3 - <<'PY'\n" + SENADO_BODY,
    ],
)
def test_a_quoted_heredoc_body_is_read_as_text(command: str) -> None:
    assert broken_rule(command, DECLARED) is None


@pytest.mark.parametrize(
    "command",
    [
        senado("<<PY"),
        CHECKOUT + f"bash <<'EOF'\n{SENADO_BODY}EOF\n",
        CHECKOUT + f"source /dev/stdin <<'EOF'\n{SENADO_BODY}EOF\n",
        CHECKOUT + f"bash \\\n  <<'EOF'\n{SENADO_BODY}EOF\n",
    ],
)
def test_a_heredoc_a_shell_reads_is_checked_as_shell(command: str) -> None:
    assert broken_rule(command, DECLARED) == (SUBSTITUTION, "$(date)")


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'X' |\ntimeout 60 true\nX\nbash\n",
        "cat <<'X' | while read -r l; do eval \"$l\"; done\ntimeout 60 true\nX\n",
        "cat <<'X' | \"$SHELL\"\ntimeout 60 true\nX\n",
        "cat <<'X' | busybox ash\ntimeout 60 true\nX\n",
        "command . /dev/stdin <<'X'\ntimeout 60 true\nX\n",
        "A=1 source /dev/stdin <<'X'\ntimeout 60 true\nX\n",
        "bash -s 'a\nb' <<'X'\ntimeout 60 true\nX\n",
        "cat > s.sh <<'X'\ntimeout 60 uv run pytest -n 8 tests/\nX\nbash s.sh\n",
        "exec > s.sh\ncat <<'X'\ntimeout 60 true\nX\n",
        "exec 3>s.sh; cat <<'X' >&3\ntimeout 60 true\nX\n",
        "cat <<'X' 1>&3\ntimeout 60 true\nX\n",
        "cat <<'X' 2>&3\ntimeout 60 true\nX\n",
        "cat <<'X' 1<&3\ntimeout 60 true\nX\n",
        "exec > s.sh\npython3 - <<'X'\ntimeout 60 true\nX\n",
    ],
)
def test_a_quoted_body_a_shell_may_read_is_checked_as_shell(command: str) -> None:
    assert broken_rule(command, DECLARED) == ("sets its own timeout", "timeout 60")


@pytest.mark.parametrize(
    "command",
    [
        "cat <<<'X'\ntimeout 60 true\nX",
        "echo \"<<'X'\"\ntimeout 60 true\nX",
        "true # <<'X'\ntimeout 60 true\nX",
    ],
)
def test_text_that_only_looks_like_a_heredoc_is_checked_as_shell(command: str) -> None:
    assert broken_rule(command, DECLARED) == ("sets its own timeout", "timeout 60")


WRITES_A_SCRIPT = "python3 - <<'X'\nopen('s.sh', 'w').write('echo $(date)')\nX\n"


@pytest.mark.parametrize(
    "runs",
    [
        "bash s.sh",
        "uv run bash s.sh",
        "chmod +x s.sh && ./s.sh",
        '"$SHELL" s.sh',
        "source s.sh",
        ". ./s.sh",
        "eval x",
        "command . s.sh",
        "builtin source s.sh",
        "env ./s.sh",
        "trap 'sh s.sh' EXIT",
        "trap '. s.sh' EXIT",
        '! "$SHELL" s.sh',
    ],
)
def test_a_row_that_may_run_a_file_it_wrote_reads_every_body_as_shell(runs: str) -> None:
    assert broken_rule(WRITES_A_SCRIPT + runs, DECLARED) == (SUBSTITUTION, "$(date)")
    assert broken_rule(runs + " && " + WRITES_A_SCRIPT, DECLARED) == (SUBSTITUTION, "$(date)")


def test_the_plan_guide_states_which_quoted_heredoc_bodies_the_rule_skips() -> None:
    guide = files("taskmanager").joinpath("guides/plan.md").read_text(encoding="utf-8")
    rule = next(line for line in guide.splitlines() if "holds no command substitution" in line)
    command = "python3 - <<'PY'\nimport os  # timeout 60\nPY\ncat <<'X'\n`x`\nX"

    assert broken_rule(command, DECLARED) is None
    assert "quoted heredoc's body only where `cat`, or `python3`" in rule
    for condition in ("no descriptor but 1 and 2", "names a shell or starts with a path"):
        assert condition in rule
    assert "`source`, `.`, `eval`, `exec`, `command`, `builtin`, or holds a `/` or `$`" in rule


def test_the_refusal_reads_label_rule_and_token() -> None:
    assert row_refusal("fast", "timeout 9 true", DECLARED) == (
        "row rule: fast: sets its own timeout: timeout 9"
    )
    assert row_refusal("fast", "true", DECLARED) is None


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "estate"
    root.mkdir()
    assert runner.invoke(app, ["init", "-C", str(root)]).exit_code == 0
    copy_repo(tmp_path / "core.git", root / "core")
    for args in (
        ("config", "set", "repos.core.gates.main.command", "true"),
        ("config", "set", "repos.core.gates.main.failing_pattern", r"^(FAIL \S+)$"),
        ("spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix"),
        ("plan", "add", "P", "--spec", "S1", "--slug", "P1"),
        (
            *("task", "add", "T", "--plan", "S1-P1", "--slug", "t", "--repo", "core"),
            *("--set", 'declared_files=["tests/unit/test_a.py"]'),
        ),
    ):
        done = runner.invoke(app, [*args, "-C", str(root)])
        assert done.exit_code == 0, done.output
    return root


def _document(command: str, *, in_target: bool = False) -> dict[str, object]:
    return {
        "spec": {"id": "S2", "title": "S2"},
        "plans": [
            {
                "id": "S2-P",
                "title": "P",
                "tasks": [
                    {
                        "id": "S2-P-t",
                        "title": "t",
                        "target_repo": "core",
                        "frontmatter": {"declared_files": ["tests/unit/test_a.py"]},
                        "verifications": [
                            {
                                "type": "test_command",
                                "target_path": command if in_target else "the-row",
                                **({} if in_target else {"expected_pattern": command}),
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _import(root: Path, command: str, *, in_target: bool = False) -> Result:
    path = root.parent / "doc.json"
    path.write_text(json.dumps(_document(command, in_target=in_target)), encoding="utf-8")
    return runner.invoke(app, ["import", "-f", str(path), "-C", str(root)])


def test_import_refuses_a_breaking_row_and_writes_nothing(tmp_path: Path) -> None:
    root = _root(tmp_path)

    done = _import(root, "timeout 60 uv run pytest tests/unit/test_a.py")

    assert done.exit_code != 0
    assert "row rule: the-row: sets its own timeout: timeout 60" in done.output
    assert runner.invoke(app, ["task", "get", "S2-P-t", "-C", str(root)]).exit_code != 0


def test_import_accepts_the_checkout_form_over_its_own_files(tmp_path: Path) -> None:
    root = _root(tmp_path)

    done = _import(root, CHECKOUT + "uv run pytest -p no:xdist tests/unit/test_a.py::test_x")

    assert done.exit_code == 0, done.output


def test_verify_add_refuses_the_same_row_with_the_same_message(tmp_path: Path) -> None:
    root = _root(tmp_path)
    args = ["verify", "add", "S1-P1-t", "-t", "test_command", "--target", "lbl", "-C", str(root)]

    refused = runner.invoke(app, [*args, "--pattern", "uv run pytest -n 2 tests/unit/test_a.py"])
    accepted = runner.invoke(app, [*args, "--pattern", "uv run pytest tests/unit/test_a.py"])

    assert refused.exit_code != 0
    assert "row rule: lbl: runs tests in parallel: -n" in refused.output
    assert accepted.exit_code == 0, accepted.output


def test_a_stored_breaking_row_holds_discovery_and_refuses_the_claim(tmp_path: Path) -> None:
    root = _root(tmp_path)
    added = runner.invoke(
        app,
        [*("verify", "add", "S1-P1-t", "-t", "test_command", "--target", "lbl"), "-C", str(root)]
        + ["--pattern", "uv run pytest tests/unit/test_a.py"],
    )
    assert added.exit_code == 0, added.output
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as conn, conn as db:
        db.execute(
            "UPDATE node_verifications SET expected_pattern = ? WHERE target_path = 'lbl'",
            ("timeout 60 uv run pytest tests/unit/test_a.py",),
        )
    reason = "row rule: lbl: sets its own timeout: timeout 60"

    found = runner.invoke(app, ["wave", "discover", "--session", "s", "-C", str(root)])
    start = runner.invoke(
        app,
        [*("task", "start", "S1-P1-t", "--agent", "a", "--session", "s"), "-C", str(root)],
    )

    first = json.loads(found.stdout.split("\n")[0])
    assert first["chosen"] == []
    assert any(reason in held for held in first["held"])
    assert reason in start.output


def _store_row(root: Path, node_id: str, label: str, pattern: str | None) -> None:
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as conn, conn as db:
        db.execute(
            "INSERT INTO node_verifications (node_id, verification_type, target_path,"
            " expected_pattern) VALUES (?, 'test_command', ?, ?)",
            (node_id, label, pattern),
        )


def test_a_command_in_target_path_is_checked_like_any_other(tmp_path: Path) -> None:
    root = _root(tmp_path)

    imported = _import(root, "echo $(pwd)", in_target=True)
    _store_row(root, "S1-P1-t", "echo $(pwd)", None)
    found = runner.invoke(app, ["wave", "discover", "--session", "s", "-C", str(root)])

    reason = "row rule: echo $(pwd): holds a command substitution other than $(mktemp -d): $(pwd)"
    assert imported.exit_code != 0
    assert reason in imported.output
    assert any(reason in held for held in json.loads(found.stdout.split("\n")[0])["held"])


def test_refused_rows_lists_each_refused_row_of_an_open_node(tmp_path: Path) -> None:
    root = _root(tmp_path)
    for slug in ("done", "gone"):
        added = runner.invoke(
            app,
            [*("task", "add", slug, "--plan", "S1-P1", "--slug", slug, "--repo", "core")]
            + ["-C", str(root)],
        )
        assert added.exit_code == 0, added.output
    bad = "timeout 60 uv run pytest tests/unit/test_a.py"
    _store_row(root, "S1-P1-t", "b-second", bad)
    _store_row(root, "S1-P1-t", "a-first", "echo $(pwd)")
    _store_row(root, "S1-P1-t", "kept", "uv run pytest tests/unit/test_a.py")
    _store_row(root, "S1-P1-t", "echo $(date)", None)
    _store_row(root, "S1-P1-done", "x", bad)
    _store_row(root, "S1-P1-gone", "y", bad)
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as conn, conn as db:
        db.execute("UPDATE nodes SET status = 'COMPLETED' WHERE id = 'S1-P1-done'")
        db.execute("UPDATE nodes SET status = 'ABANDONED' WHERE id = 'S1-P1-gone'")

    lines = refused_rows(read_graph(closed_with_test(DatabaseManager(root / ".taskmanager"))))

    assert lines == [
        "S1-P1-t: row rule: b-second: sets its own timeout: timeout 60",
        "S1-P1-t: row rule: a-first: holds a command substitution other than $(mktemp -d): $(pwd)",
        (
            "S1-P1-t: row rule: echo $(date): holds a command substitution other than "
            "$(mktemp -d): $(date)"
        ),
    ]
