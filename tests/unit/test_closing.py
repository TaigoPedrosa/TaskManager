import pytest
from support import closing


class Probe:
    def __init__(self, order: list[str], name: str, fails: bool = False) -> None:
        self.order, self.name, self.fails = order, name, fails

    def close(self) -> None:
        self.order.append(self.name)
        if self.fails:
            raise OSError(self.name)


def run(registered: list[Probe]) -> None:
    gen = closing._close_registered.__wrapped__()
    next(gen)
    for probe in registered:
        assert closing.closed_with_test(probe) is probe
    next(gen, None)


def test_registered_objects_close_in_reverse_order() -> None:
    order: list[str] = []
    run([Probe(order, "a"), Probe(order, "b"), Probe(order, "c")])
    assert order == ["c", "b", "a"]


def test_a_close_that_raises_is_reported_and_the_rest_still_close() -> None:
    order: list[str] = []
    with pytest.raises(ExceptionGroup) as raised:
        run([Probe(order, "a"), Probe(order, "b", fails=True), Probe(order, "c")])
    assert order == ["c", "b", "a"]
    assert [str(e) for e in raised.value.exceptions] == ["b"]


def test_what_a_dead_test_left_registered_is_not_closed_by_the_next() -> None:
    order: list[str] = []
    closing.closed_with_test(Probe(order, "stale"))
    run([])
    assert order == []
