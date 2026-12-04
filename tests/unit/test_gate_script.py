import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "gate"

# Stands in for `uv` and `node`: records each call and its TM_SEED_CACHE, fails the steps named in
# STUB_FAIL, and hands `uv run pytest` to the real pytest.
STUB = f"""#!{sys.executable}
import json, os, sys

tool = os.path.basename(sys.argv[0])
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({{"tool": tool, "args": args, "seed": os.environ.get("TM_SEED_CACHE"), "seed_files": sorted(os.listdir(os.environ["TM_SEED_CACHE"])) if os.path.isdir(os.environ.get("TM_SEED_CACHE", "")) else None}}) + "\\n")
if tool == "uv" and args[:2] == ["run", "pytest"] and "STUB_REAL_PYTEST" in os.environ:
    os.execv({sys.executable!r}, [{sys.executable!r}, "-m", "pytest", *args[2:]])
step = args[1] if tool == "uv" else tool
sys.exit(1 if step in os.environ.get("STUB_FAIL", "").split(",") else 0)
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("uv", "node"):
        (bin_dir / tool).write_text(STUB, encoding="utf-8")
        (bin_dir / tool).chmod(0o755)
    root = tmp_path / "project"
    root.mkdir()
    return root


def gate(
    project: Path, *args: str, fail: str = "", real_pytest: bool = False
) -> subprocess.CompletedProcess[str]:
    bin_dir = project.parent / "bin"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_LOG": str(project.parent / "calls.jsonl"),
        "STUB_FAIL": fail,
    }
    env.pop("TM_SEED_CACHE", None)
    if real_pytest:
        env["STUB_REAL_PYTEST"] = "1"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def absent_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.startswith("ABSENT ")]


def calls(project: Path) -> list[dict[str, object]]:
    log = project.parent / "calls.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_every_step_runs_in_order_with_the_contract_commands(project: Path) -> None:
    run = gate(project, "--workers", "3", "--junit", "out")

    assert run.returncode == 0
    steps = [[c["tool"], *c["args"]] for c in calls(project)]  # type: ignore[misc]
    assert steps == [
        ["uv", "run", "ruff", "check", "."],
        ["uv", "run", "ruff", "format", "--check", "."],
        ["uv", "run", "mypy"],
        [
            "uv", "run", "pytest", "-n", "3", "-q", "-p", "no:cacheprovider",
            "-o", "junit_family=xunit1", "--junitxml=out/pytest.xml",
            "--cov=taskmanager", "--cov-branch", "--cov-report=json:.gate/coverage.json",
        ],
        ["uv", "run", "python", "scripts/coverage_floor.py", "check", ".gate/coverage.json"],
        [
            "node", "--test", "--test-concurrency=3", "--test-reporter=spec",
            "--test-reporter-destination=stdout", "--test-reporter=junit",
            "--test-reporter-destination=out/node.xml", "tests/**/*.test.mjs",
        ],
    ]  # fmt: skip


def test_a_red_step_is_named_and_the_later_steps_still_run(project: Path) -> None:
    run = gate(project, fail="ruff,mypy,python")

    assert run.returncode == 1
    assert run.stdout.splitlines() == ["GATE ruff-check", "GATE ruff-format", "GATE mypy"]
    assert len(calls(project)) == 6


def test_the_seed_cache_reaches_the_pytest_and_the_node_step(project: Path) -> None:
    gate(project, "--junit", "out")

    seeds = {c["seed"] for c in calls(project) if c["tool"] == "node" or "pytest" in c["args"]}  # type: ignore[operator]
    assert seeds == {"out/seeds"}


def test_a_second_run_in_one_directory_reads_no_seeded_estate_the_first_left(project: Path) -> None:
    gate(project, "--junit", "out")
    (project / "out" / "seeds" / "built-by-the-first-run").write_text("", encoding="utf-8")
    (project.parent / "calls.jsonl").unlink()

    gate(project, "--junit", "out")

    seen = [c["seed_files"] for c in calls(project) if c["tool"] == "node" or "pytest" in c["args"]]  # type: ignore[operator]
    assert seen == [[], []]


def test_a_seed_cache_the_caller_sets_is_left_alone(project: Path) -> None:
    kept = project.parent / "kept"
    kept.mkdir()
    (kept / "estate").write_text("", encoding="utf-8")
    bin_dir = project.parent / "bin"
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--junit", "out"],
        cwd=project,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(project.parent / "calls.jsonl"),
            "TM_SEED_CACHE": str(kept),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert run.returncode == 0
    assert {c["seed"] for c in calls(project) if c["tool"] == "node"} == {str(kept)}
    assert (kept / "estate").exists()


def write_fixture_tests(project: Path) -> None:
    (project / "test_one.py").write_text(
        "def test_passes():\n    assert True\n\ndef test_fails():\n    assert False\n",
        encoding="utf-8",
    )
    (project / "test_two.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")


def test_a_rerun_reports_absent_ids_and_fails_on_a_failing_one(project: Path) -> None:
    write_fixture_tests(project)
    ids = project / "ids.txt"
    ids.write_text(
        "test_one.py::test_passes\ntest_one.py::test_fails\n"
        "test_one.py::test_renamed\ntest_gone.py::test_x\n",
        encoding="utf-8",
    )

    run = gate(project, "--rerun", str(ids), "--junit", "out", real_pytest=True)

    cases = ET.parse(project / "out" / "rerun.xml").getroot().findall("testcase")
    assert run.returncode == 1
    assert sorted(absent_lines(run.stdout)) == [
        "ABSENT test_gone.py::test_x",
        "ABSENT test_one.py::test_renamed",
    ]
    assert sorted((c.get("name"), c.find("failure") is not None) for c in cases) == [
        ("test_fails", True),
        ("test_passes", False),
    ]


def test_a_rerun_of_a_passing_id_exits_zero(project: Path) -> None:
    write_fixture_tests(project)
    ids = project / "ids.txt"
    ids.write_text("test_two.py::test_other\n", encoding="utf-8")

    run = gate(project, "--rerun", str(ids), "--junit", "out", real_pytest=True)

    assert (run.returncode, absent_lines(run.stdout)) == (0, [])


def test_a_rerun_runs_a_gate_step_again_and_reports_a_coverage_id_without_running(
    project: Path,
) -> None:
    ids = project / "ids.txt"
    ids.write_text("GATE mypy\nCOVERAGE taskmanager.x:f\n", encoding="utf-8")

    run = gate(project, "--rerun", str(ids), "--junit", "out", fail="mypy")

    cases = ET.parse(project / "out" / "rerun.xml").getroot().findall("testcase")
    assert run.returncode == 1
    assert [[c["tool"], *c["args"]] for c in calls(project)] == [["uv", "run", "mypy"]]  # type: ignore[misc]
    assert [(c.get("name"), c.find("failure") is not None) for c in cases] == [
        ("GATE mypy", True),
        ("COVERAGE taskmanager.x:f", True),
    ]
