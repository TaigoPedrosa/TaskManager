import pytest

from taskmanager.core.rollup import rollup
from taskmanager.core.status import Status

S = Status


@pytest.mark.parametrize(
    ("current", "children", "derived"),
    [
        (S.READY, [], S.READY),
        (S.IMPLEMENTED, [], S.READY),
        (S.READY, [S.READY], S.READY),
        (S.READY, [S.DONE, S.IMPLEMENTING], S.READY),
        (S.READY, [S.DONE], S.IMPLEMENTED),
        (S.READY, [S.DONE, S.DONE], S.IMPLEMENTED),
        (S.READY, [S.DONE, S.DEFERRED, S.ABANDONED, S.SUPERSEDED], S.IMPLEMENTED),
        (S.IMPLEMENTED, [S.DONE], S.IMPLEMENTED),
        (S.REVIEWED, [S.DONE], S.REVIEWED),
        (S.FIXED, [S.DONE], S.FIXED),
        (S.IMPLEMENTED, [S.DONE, S.READY], S.READY),
        (S.REVIEWED, [S.DONE, S.FAILED], S.READY),
        (S.FIXED, [S.DONE, S.READY], S.READY),
        (S.READY, [S.SUPERSEDED], S.DONE),
        (S.READY, [S.SUPERSEDED, S.SUPERSEDED], S.DONE),
        (S.READY, [S.SUPERSEDED, S.DEFERRED], S.DEFERRED),
        (S.READY, [S.ABANDONED, S.DEFERRED], S.DEFERRED),
        (S.READY, [S.ABANDONED], S.ABANDONED),
        (S.READY, [S.ABANDONED, S.SUPERSEDED], S.ABANDONED),
        (S.IMPLEMENTED, [S.DEFERRED], S.DEFERRED),
    ],
)
def test_a_container_status_is_derived_from_its_counted_children(
    current: Status, children: list[Status], derived: Status
) -> None:
    assert rollup(current, children) == derived


@pytest.mark.parametrize(
    "current",
    [
        S.REVIEWING,
        S.FIXING,
        S.MERGING,
        S.IMPLEMENTING,
        S.DONE,
        S.FAILED,
        S.DEFERRED,
        S.ABANDONED,
        S.SUPERSEDED,
    ],
)
@pytest.mark.parametrize("children", [[], [S.READY], [S.DONE], [S.DEFERRED]])
def test_a_status_the_container_holds_on_its_own_is_never_re_derived(
    current: Status, children: list[Status]
) -> None:
    assert rollup(current, children) == current
