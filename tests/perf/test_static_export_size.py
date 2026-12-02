"""The static export's file size for the 1,000-node estate, recorded for the report."""

from collections.abc import Callable
from pathlib import Path

import pytest

from taskmanager.web.static_export import export_static_html

pytestmark = pytest.mark.xdist_group("perf-estate")

# 1 spec + 111 plans + 111 * 8 tasks = 1,000 nodes, matching the other perf suites' estate math.
_MAX_EXPORT_BYTES = 20_000_000


def test_export_size_on_the_1000_node_estate(
    estate_copy: Callable[[int], Path], tmp_path: Path
) -> None:
    root = estate_copy(1000)
    out = export_static_html(root, tmp_path / "export.html")
    size = out.stat().st_size
    print(f"static export size at 1,000 nodes: {size:,} bytes")
    assert size <= _MAX_EXPORT_BYTES
