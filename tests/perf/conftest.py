"""Seeded estates of the perf sizes, each a private copy of the session's template estate."""

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from estate import seed

from taskmanager.db.node_repo import NodeRepository


@pytest.fixture
def seeded(
    estate_template: Path, tmp_path_factory: pytest.TempPathFactory
) -> Callable[..., tuple[Path, NodeRepository]]:
    """`seeded(**SMALL)`: a new estate holding that many nodes, and its repository."""

    def make(**size: int) -> tuple[Path, NodeRepository]:
        root = tmp_path_factory.mktemp("perf") / "estate"
        shutil.copytree(estate_template, root, symlinks=True)
        return root, seed(root, **size)

    return make
