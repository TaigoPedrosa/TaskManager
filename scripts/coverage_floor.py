"""Coverage floor of the uncut suite: which functions of `src/taskmanager` the tests enter.

`measure` is the only writer of `tests/coverage/floor.json`. `check` reads `src/` from the working
directory, so it runs from a checkout of the ref it judges.
"""

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

PACKAGE = "taskmanager"
SRC = Path("src") / PACKAGE
FLOOR = Path("tests") / "coverage" / "floor.json"
BRANCH_TOLERANCE = 0.01
PART_SECONDS = 300
PYTEST_COMMON = ["-p", "no:cacheprovider", "-q", f"--cov={PACKAGE}", "--cov-branch"]


def module_name(path: Path) -> str:
    parts = list(path.with_suffix("").relative_to(SRC.parent).parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def modules() -> dict[str, Path]:
    return {module_name(path): path for path in sorted(SRC.rglob("*.py"))}


def function_entries(path: Path) -> dict[str, int]:
    """Each function's qualified name with the line whose execution means the call entered it.

    A body that is only a docstring has no such line: coverage never counts the docstring.
    """
    found: dict[str, int] = {}

    def walk(body: Sequence[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                name = f"{prefix}{node.name}"
                statements = node.body
                first = statements[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    statements = statements[1:]
                if statements:
                    found[name] = statements[0].lineno
                walk(node.body, f"{name}.")
            elif isinstance(node, ast.If | ast.Try | ast.With | ast.For | ast.While):
                for field in ("body", "orelse", "finalbody"):
                    walk(getattr(node, field, []), prefix)
                for handler in getattr(node, "handlers", []):
                    walk(handler.body, prefix)

    walk(ast.parse(path.read_text(encoding="utf-8")).body, "")
    return found


def source_key(reported: str) -> str | None:
    """The module a coverage report path belongs to, whatever directory the report was cut in."""
    posix = Path(reported).as_posix()
    marker = f"{SRC.as_posix()}/"
    if marker in posix:
        tail = posix[posix.index(marker) :]
    elif posix.startswith(f"{PACKAGE}/"):
        tail = f"src/{posix}"
    else:
        return None
    return module_name(Path(tail))


def read_report(report: dict[str, Any]) -> tuple[dict[str, set[int]], dict[str, float]]:
    executed: dict[str, set[int]] = {}
    branches: dict[str, float] = {}
    for reported, data in report["files"].items():
        key = source_key(reported)
        if key is None:
            continue
        executed[key] = set(data["executed_lines"])
        total = data["summary"].get("num_branches", 0)
        branches[key] = data["summary"].get("covered_branches", 0) / total if total else 1.0
    return executed, branches


def entered_functions(executed: dict[str, set[int]]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for name, path in modules().items():
        lines = executed.get(name, set())
        result[name] = {func for func, line in function_entries(path).items() if line in lines}
    return result


def load_floor() -> dict[str, Any]:
    floor: dict[str, Any] = json.loads(FLOOR.read_text(encoding="utf-8"))["modules"]
    return floor


def judge_report(report: dict[str, Any]) -> list[str]:
    floor = load_floor()
    executed, branches = read_report(report)
    entered = entered_functions(executed)
    failures: list[str] = []
    for name, module in floor.items():
        for func in module["functions"]:
            if func in function_entries_of(name) and func not in entered.get(name, set()):
                failures.append(f"COVERAGE {name}:{func}")
        if (
            name in modules()
            and branches.get(name, 0.0) < module["branches"] - BRANCH_TOLERANCE - 1e-9
        ):
            failures.append(f"COVERAGE {name}:branches")
    return failures


def function_entries_of(name: str) -> dict[str, int]:
    path = modules().get(name)
    return function_entries(path) if path else {}


def judge_files(report: dict[str, Any], old: set[str]) -> list[str]:
    executed, _ = read_report(report)
    entered = entered_functions(executed)
    failures: list[str] = []
    for name, module in load_floor().items():
        existing = function_entries_of(name)
        for func, tests in module["functions"].items():
            if func in existing and set(tests) <= old and func not in entered.get(name, set()):
                failures.append(f"COVERAGE {name}:{func}")
    return failures


def clean_env() -> dict[str, str]:
    """A parent run under coverage must not leak its own measurement into the child's."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE", "COVERAGE"))
    }


def run_pytest(
    files: Iterable[str], data_file: Path, extra: Sequence[str], timeout: int | None
) -> int:
    env = clean_env()
    env["COVERAGE_FILE"] = str(data_file)
    # Python 3.14's default sysmon core drops every dynamic context after the first test.
    env["COVERAGE_CORE"] = "ctrace"
    command = [sys.executable, "-m", "pytest", *PYTEST_COMMON, *extra, *files]
    try:
        return subprocess.run(
            command, env=env, timeout=timeout, stdout=sys.stderr, check=False
        ).returncode
    except subprocess.TimeoutExpired:
        print(f"coverage_floor: part exceeded {timeout} s", file=sys.stderr)
        return 124


def split_parts(files: list[str], count: int) -> list[list[str]]:
    """Largest files first onto the lightest part, so no part runs far past the others."""
    parts: list[list[str]] = [[] for _ in range(count)]
    weights = [0] * count
    for file in sorted(files, key=lambda f: Path(f).stat().st_size, reverse=True):
        lightest = weights.index(min(weights))
        parts[lightest].append(file)
        weights[lightest] += Path(file).stat().st_size
    return [part for part in parts if part]


def test_files() -> list[str]:
    """The suite minus this script's own test, which needs the floor this run writes."""
    return sorted(
        path.as_posix()
        for path in Path("tests").rglob("test_*.py")
        if path.name != "test_coverage_floor.py"
    )


def reduce_contexts(contexts: Iterable[str]) -> set[str]:
    return {ctx.split("|")[0].split("::")[0] for ctx in contexts if ctx}


def measure(parts: int, workers: int) -> int:
    from coverage import Coverage

    work = Path(tempfile.mkdtemp(prefix="coverage-floor-"))
    try:
        data_files: list[str] = []
        for number, files in enumerate(split_parts(test_files(), parts)):
            data_file = work / f".coverage.part{number}"
            began = time.monotonic()
            code = run_pytest(
                files,
                data_file,
                ["--cov-context=test", "--cov-report=", "-n", str(workers)],
                PART_SECONDS,
            )
            print(
                f"part {number}: {len(files)} files, {time.monotonic() - began:.0f} s, exit {code}"
            )
            if code != 0:
                return code
            data_files.append(str(data_file))

        combined = work / ".coverage"
        cov = Coverage(data_file=str(combined), branch=True, source=[str(SRC)])
        cov.combine(data_files, keep=True)
        cov.save()
        cov.load()
        report_path = work / "report.json"
        cov.json_report(outfile=str(report_path), ignore_errors=True)
        _, branches = read_report(json.loads(report_path.read_text(encoding="utf-8")))

        data = cov.get_data()
        by_path = {Path(name).resolve(): name for name in data.measured_files()}
        result: dict[str, dict[str, Any]] = {}
        for name, path in modules().items():
            reported = by_path.get(path.resolve())
            contexts = data.contexts_by_lineno(reported) if reported else {}
            functions: dict[str, list[str]] = {}
            for func, line in function_entries(path).items():
                tests = reduce_contexts(contexts.get(line, []))
                if tests:
                    functions[func] = sorted(tests)
            result[name] = {
                "branches": round(branches.get(name, 1.0), 4),
                "functions": dict(sorted(functions.items())),
            }
        FLOOR.parent.mkdir(parents=True, exist_ok=True)
        FLOOR.write_text(
            json.dumps({"modules": result}, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_for_report(files: list[str], extra: Sequence[str]) -> tuple[int, dict[str, Any]]:
    work = Path(tempfile.mkdtemp(prefix="coverage-floor-"))
    try:
        report_path = work / "coverage.json"
        code = run_pytest(
            files,
            work / ".coverage",
            ["-p", "no:xdist", f"--cov-report=json:{report_path}", *extra],
            None,
        )
        report = (
            json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
        )
        return code, report or {"files": {}}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def normalise(paths: Iterable[str]) -> set[str]:
    return {Path(os.path.relpath(path)).as_posix() for path in paths}


def report_failures(failures: list[str]) -> int:
    for line in failures:
        print(line)
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="coverage_floor")
    commands = parser.add_subparsers(dest="command", required=True)
    measuring = commands.add_parser("measure", help="write the floor from the whole suite")
    measuring.add_argument("--parts", type=int, default=24)
    measuring.add_argument("--workers", type=int, default=4)
    checking = commands.add_parser("check", help="judge a coverage.json or a file set")
    checking.add_argument("report", nargs="?")
    checking.add_argument("--files", nargs="+")

    if argv and argv[0] == "check" and "--" in argv:
        split = argv.index("--")
        args = parser.parse_args(argv[:split])
        new_files = argv[split + 1 :]
    else:
        args = parser.parse_args(argv)
        new_files = []

    if args.command == "measure":
        return measure(args.parts, args.workers)
    if args.files:
        if not new_files:
            parser.error("check --files <old files> -- <new files>")
        code, report = run_for_report(new_files, [])
        failures = judge_files(report, normalise(args.files))
        return max(report_failures(failures), 1 if code else 0)
    if not args.report:
        parser.error("check <coverage.json>")
    return report_failures(judge_report(json.loads(Path(args.report).read_text(encoding="utf-8"))))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
