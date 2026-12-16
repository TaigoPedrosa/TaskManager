"""A seeded variant is built once however many workers ask for it, and each test copies it."""

import threading
import time
from pathlib import Path

import pytest
from support.seeds import recording, relocate, variant_dir

WAIT = 30


def test_two_workers_asking_for_one_variant_build_it_once(tmp_path: Path) -> None:
    builds: list[str] = []
    inside = threading.Event()
    release = threading.Event()

    def build(variant: str, estate: Path) -> str:
        builds.append(variant)
        (estate / "marker").write_text("built")
        inside.set()
        assert release.wait(WAIT), "the second worker never started"
        return "{}"

    found: list[Path] = []

    def worker() -> None:
        found.append(variant_dir("full", tmp_path, build))

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert inside.wait(WAIT), "the first worker never reached the build"
    second.start()
    assert second.is_alive()
    release.set()
    first.join(WAIT)
    second.join(WAIT)

    assert builds == ["full"]
    assert len(found) == 2
    assert found[0] == found[1]


def test_a_build_records_its_cpu_seconds_and_a_found_variant_keeps_them(tmp_path: Path) -> None:
    builds: list[str] = []

    def build(variant: str, estate: Path) -> str:
        builds.append(variant)
        until = time.process_time() + 0.2
        while time.process_time() < until:
            pass
        return "{}"

    first = variant_dir("full", tmp_path, build)
    recorded = (first / "cpu_seconds").read_text()
    second = variant_dir("full", tmp_path, build)

    assert builds == ["full"]
    assert second == first
    assert (second / "cpu_seconds").read_text() == recorded
    assert float(recorded) >= 0.1


def test_a_recording_is_made_once_with_its_cpu_seconds_and_a_found_one_keeps_them(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def record(script: str, scratch: Path) -> str:
        calls.append(script)
        until = time.process_time() + 0.2
        while time.process_time() < until:
            pass
        return "{}"

    first = recording("record_frames.py", tmp_path, record)
    second = recording("record_frames.py", tmp_path, record)

    assert calls == ["record_frames.py"]
    assert second == first
    assert float(first.with_suffix(".cpu_seconds").read_text()) >= 0.1


def test_a_build_that_fails_leaves_nothing_and_the_next_asker_builds(tmp_path: Path) -> None:
    def broken(variant: str, estate: Path) -> str:
        raise RuntimeError("the build failed")

    with pytest.raises(RuntimeError, match="the build failed"):
        variant_dir("full", tmp_path, broken)

    built = variant_dir("full", tmp_path, lambda variant, estate: "{}")

    assert (built / "seed.json").exists()


def test_a_write_to_one_copy_is_absent_from_the_next(tmp_path: Path) -> None:
    def build(variant: str, estate: Path) -> str:
        (estate / "state.txt").write_text("seeded")
        return "{}"

    built = variant_dir("full", tmp_path / "cache", build)
    old = (built / "root").read_text()
    first = relocate(built / "estate", tmp_path / "one", old)
    (first / "state.txt").write_text("changed")
    second = relocate(built / "estate", tmp_path / "two", old)

    assert (second / "state.txt").read_text() == "seeded"
    assert (built / "estate" / "state.txt").read_text() == "seeded"
