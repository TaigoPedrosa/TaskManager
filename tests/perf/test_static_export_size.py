"""The static export stays within one size cap, from a larger estate to a 1,000-node one."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from estate import LARGE, SCALE

from taskmanager.web.static_export import export_static_html

_MAX_EXPORT_BYTES = 20_000_000


def _export_size(root: Path, out: Path) -> int:
    return export_static_html(root, out).stat().st_size


def test_the_export_of_a_larger_estate_stays_within_the_size_cap(
    seeded: Callable[..., Any], tmp_path: Path
) -> None:
    size = _export_size(seeded(**LARGE)[0], tmp_path / "export.html")
    assert size <= _MAX_EXPORT_BYTES


@pytest.mark.scale
def test_the_export_at_1000_nodes_stays_within_the_size_cap(
    seeded: Callable[..., Any], tmp_path: Path
) -> None:
    size = _export_size(seeded(**SCALE)[0], tmp_path / "export.html")
    assert size <= _MAX_EXPORT_BYTES
