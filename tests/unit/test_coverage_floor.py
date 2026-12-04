import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "coverage_floor.py"

MODULE = """def used(flag):
    if flag:
        return 1
    return 2


def other():
    return 3


def never_in_part():
    return 4
"""

ALL = """from taskmanager.a import never_in_part, other, used


def test_all():
    assert (used(True), used(False), other(), never_in_part()) == (1, 2, 3, 4)
"""

PART = """from taskmanager.a import other, used


def test_part():
    assert (used(True), used(False), other()) == (1, 2, 3)
"""

ONE_BRANCH = """from taskmanager.a import other, used


def test_one_branch():
    assert (used(True), other()) == (1, 3)
"""


def run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def coverage_json(cwd: Path, *files: str) -> Path:
    out = cwd / "run.json"
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:xdist",
            "-p",
            "no:cacheprovider",
            "-q",
            "--cov=taskmanager",
            "--cov-branch",
            f"--cov-report=json:{out}",
            *files,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={"PATH": "", "COVERAGE_FILE": str(cwd / ".cov-run")},
    )
    assert out.exists(), done.stdout + done.stderr
    return out


@pytest.fixture(scope="module")
def package(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("package")
    (root / "src" / "taskmanager").mkdir(parents=True)
    (root / "src" / "taskmanager" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "taskmanager" / "a.py").write_text(MODULE, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_all.py").write_text(ALL, encoding="utf-8")
    (root / "tests" / "test_part.py").write_text(PART, encoding="utf-8")
    (root / "tests" / "test_one_branch.py").write_text(ONE_BRANCH, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n', encoding="utf-8"
    )
    measured = run(root, "measure", "--parts", "2", "--workers", "1")
    assert measured.returncode == 0, measured.stdout + measured.stderr
    return root


def test_measure_records_each_entered_function_with_its_test_files(package: Path) -> None:
    floor = json.loads((package / "tests" / "coverage" / "floor.json").read_text())["modules"]
    functions = floor["taskmanager.a"]["functions"]
    assert functions["never_in_part"] == ["tests/test_all.py"]
    assert functions["other"] == [
        "tests/test_all.py",
        "tests/test_one_branch.py",
        "tests/test_part.py",
    ]
    assert floor["taskmanager.a"]["branches"] == 1.0
    assert "taskmanager" in floor


def test_check_prints_each_function_no_test_entered_and_fails(package: Path) -> None:
    report = coverage_json(package, "tests/test_part.py")
    done = run(package, "check", str(report))
    assert done.returncode != 0
    assert done.stdout.splitlines() == ["COVERAGE taskmanager.a:never_in_part"]


def test_check_prints_a_module_whose_branch_fraction_fell(package: Path) -> None:
    report = coverage_json(package, "tests/test_all.py", "tests/test_one_branch.py")
    assert run(package, "check", str(report)).returncode == 0
    narrowed = package / "narrowed.json"
    data = json.loads(report.read_text())
    for entry in data["files"].values():
        entry["summary"]["covered_branches"] = 0
    narrowed.write_text(json.dumps(data), encoding="utf-8")
    done = run(package, "check", str(narrowed))
    assert done.returncode != 0
    assert "COVERAGE taskmanager.a:branches" in done.stdout.splitlines()


def test_a_function_gone_from_src_is_not_a_failure(package: Path, tmp_path: Path) -> None:
    trimmed = tmp_path / "trimmed"
    trimmed.mkdir()
    (trimmed / "src" / "taskmanager").mkdir(parents=True)
    (trimmed / "src" / "taskmanager" / "__init__.py").write_text("", encoding="utf-8")
    (trimmed / "src" / "taskmanager" / "a.py").write_text(
        MODULE.split("def never_in_part")[0], encoding="utf-8"
    )
    (trimmed / "tests" / "coverage").mkdir(parents=True)
    (trimmed / "tests" / "coverage" / "floor.json").write_text(
        (package / "tests" / "coverage" / "floor.json").read_text(), encoding="utf-8"
    )
    report = package / "full.json"
    report.write_text(coverage_json(package, "tests/test_part.py").read_text(), encoding="utf-8")
    assert run(trimmed, "check", str(report)).returncode == 0


def test_check_files_fails_a_function_only_the_old_files_entered(package: Path) -> None:
    done = run(package, "check", "--files", "tests/test_all.py", "--", "tests/test_part.py")
    assert done.returncode != 0
    assert done.stdout.splitlines() == ["COVERAGE taskmanager.a:never_in_part"]


def test_check_files_passes_when_the_new_files_enter_what_the_old_ones_did(package: Path) -> None:
    done = run(package, "check", "--files", "tests/test_part.py", "--", "tests/test_all.py")
    assert done.returncode == 0, done.stdout + done.stderr


def test_check_files_passes_a_function_another_test_file_still_enters(package: Path) -> None:
    idle = package / "tests" / "test_idle.py"
    idle.write_text("def test_idle():\n    assert True\n", encoding="utf-8")
    try:
        done = run(package, "check", "--files", "tests/test_part.py", "--", "tests/test_idle.py")
    finally:
        idle.unlink()
    assert (done.returncode, done.stdout) == (0, "")


def test_check_files_fails_when_a_new_test_fails(package: Path) -> None:
    broken = package / "tests" / "test_broken.py"
    broken.write_text("def test_broken():\n    assert False\n", encoding="utf-8")
    try:
        done = run(package, "check", "--files", "tests/test_part.py", "--", "tests/test_broken.py")
    finally:
        broken.unlink()
    assert done.returncode != 0


def test_the_committed_floor_holds_every_module_and_a_test_file_for_each_function() -> None:
    floor = json.loads((ROOT / "tests" / "coverage" / "floor.json").read_text())["modules"]
    sources = {
        ".".join(
            p.with_suffix("").relative_to(ROOT / "src").parts[:-1]
            if p.stem == "__init__"
            else p.with_suffix("").relative_to(ROOT / "src").parts
        )
        for p in (ROOT / "src" / "taskmanager").rglob("*.py")
    }
    assert sources <= set(floor)
    assert [
        f"{module}:{func}"
        for module, entry in floor.items()
        for func, tests in entry["functions"].items()
        if not tests
    ] == []
