"""A refusal never names an owner-only command as its reader's fix."""

from pathlib import Path

import pytest
import typer

from taskmanager.cli.common import _PRE_LIFECYCLE, _get_root
from taskmanager.db.connection import PRE_LIFECYCLE_MESSAGE


def test_a_missing_estate_refusal_says_the_owner_runs_init(tmp_path: Path) -> None:
    with pytest.raises(typer.BadParameter) as refused:
        _get_root(tmp_path)
    assert refused.value.message == (
        f"no .taskmanager at {tmp_path.resolve()}: pass -C or set TM_ROOT; "
        "the owner runs `tm init` there"
    )


def test_the_pre_lifecycle_refusal_says_the_owner_moves_the_estate() -> None:
    assert _PRE_LIFECYCLE == PRE_LIFECYCLE_MESSAGE
    assert "the owner moves it with `tm init --archive`" in _PRE_LIFECYCLE
    assert _PRE_LIFECYCLE.endswith("stop and report")
