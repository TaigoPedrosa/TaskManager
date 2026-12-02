"""Every test that reads a heavy estate fixture shares one xdist group, so `--dist loadgroup`
builds each estate on one worker."""

from pathlib import Path

import pytest

GROUP_OF_FIXTURE = {
    "estate_100": "perf-estate",
    "estate_1000": "perf-estate",
    "estate_copy": "perf-estate",
    "built_1000": "perf-estate",
    "fresh_full_root": "seeded-estate",
    "seeded_overflow_root": "seeded-estate",
}


class _Collected:
    def __init__(self) -> None:
        self.items: list[pytest.Item] = []

    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        self.items = list(items)


def _group(item: pytest.Item) -> str | None:
    marker = item.get_closest_marker("xdist_group")
    return str(marker.args[0] if marker.args else marker.kwargs.get("name")) if marker else None


def test_every_test_reading_a_heavy_estate_is_in_that_estates_group() -> None:
    collected = _Collected()
    code = pytest.main(
        [
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-o",
            "addopts=",
            str(Path(__file__).parents[1]),
        ],
        plugins=[collected],
    )
    assert code == 0
    users = [
        (item, GROUP_OF_FIXTURE[name])
        for item in collected.items
        for name in getattr(item, "fixturenames", ())
        if name in GROUP_OF_FIXTURE
    ]
    assert len(users) > 10
    assert [item.nodeid for item, group in users if _group(item) != group] == []
