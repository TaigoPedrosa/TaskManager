"""Importing a document whose spec and plan share an id is refused before it touches the engine,
so the refusal costs the same statements on a small estate and a larger one."""

from collections.abc import Callable
from typing import Any

import pytest
from estate import LARGE, SMALL, count_statements

from taskmanager.db.node_repo import NodeRepository
from taskmanager.renderers.importers import BulkImporter


def _dup_id_shape() -> dict[str, Any]:
    return {
        "spec": {"id": "DUP", "title": "spec"},
        "plans": [{"id": "DUP", "title": "plan", "tasks": [{"id": "DUP-a", "title": "a"}]}],
    }


def _refusal_statements(node_repo: NodeRepository) -> int:
    importer = BulkImporter(node_repo)
    with (
        count_statements(node_repo.db) as count,
        pytest.raises(ValueError, match="nothing written"),
    ):
        importer.import_dict(_dup_id_shape())
    assert node_repo.get_node("DUP") is None
    return count[0]


def test_a_duplicate_id_import_refuses_with_the_same_statements_on_a_small_and_a_larger_estate(
    seeded: Callable[..., Any],
) -> None:
    counts = [_refusal_statements(seeded(**size)[1]) for size in (SMALL, LARGE)]
    assert counts[0] == counts[1]
