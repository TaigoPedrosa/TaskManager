"""The 100- and 1,000-node estates, built once per session and handed out as copies."""

from collections.abc import Callable
from pathlib import Path

import pytest
from estate import built, copy_of

# One spec + `plans` plans + `plans * 8` tasks: 11 plans seed 100 nodes, 111 seed 1,000.
ESTATE_PLANS = {100: 11, 1000: 111}


@pytest.fixture(scope="session")
def estate_100() -> Path:
    return built(ESTATE_PLANS[100])


@pytest.fixture(scope="session")
def estate_1000() -> Path:
    return built(ESTATE_PLANS[1000])


@pytest.fixture
def estate_copy(
    tmp_path_factory: pytest.TempPathFactory, estate_100: Path, estate_1000: Path
) -> Callable[[int], Path]:
    """`estate_copy(1000)`: a private copy of the built estate of that node count."""
    del estate_100, estate_1000

    def make(size: int) -> Path:
        return copy_of(ESTATE_PLANS[size], tmp_path_factory.mktemp(f"estate{size}-"))

    return make
