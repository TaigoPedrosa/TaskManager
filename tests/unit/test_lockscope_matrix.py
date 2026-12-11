import pytest

from taskmanager.core.enums import LockType
from taskmanager.core.lockscope import LockKey, conflicts, parse_key, union_keys

EX = LockType.EXCLUSIVE
SH = LockType.SHARED


def key(text: str, mode: LockType) -> LockKey:
    return LockKey(parse_key(text), mode)


@pytest.mark.parametrize(
    ("a_mode", "b_mode", "expected"),
    [(EX, EX, True), (EX, SH, True), (SH, EX, True), (SH, SH, False)],
)
def test_the_same_scope_conflicts_unless_both_are_shared(
    a_mode: LockType, b_mode: LockType, expected: bool
) -> None:
    assert conflicts(key("a.py::A", a_mode), key("a.py::A", b_mode)) is expected


@pytest.mark.parametrize(
    ("ancestor", "descendant", "expected"),
    [
        (EX, EX, True),
        (EX, SH, True),
        (SH, EX, False),
        (SH, SH, False),
    ],
)
def test_an_ancestor_conflicts_with_its_descendant_only_when_it_is_exclusive(
    ancestor: LockType, descendant: LockType, expected: bool
) -> None:
    a, d = key("a.py::Config", ancestor), key("a.py::Config.load", descendant)
    assert conflicts(a, d) is expected
    assert conflicts(d, a) is expected


@pytest.mark.parametrize("a_mode", [EX, SH])
@pytest.mark.parametrize("b_mode", [EX, SH])
def test_disjoint_scopes_and_other_paths_never_conflict(a_mode: LockType, b_mode: LockType) -> None:
    assert not conflicts(key("a.py::Config", a_mode), key("a.py::Store", b_mode))
    assert not conflicts(key("a.py::Config", a_mode), key("b.py::Config", b_mode))
    assert not conflicts(key("a.py::Config.x", a_mode), key("a.py::Config.y", b_mode))


def test_the_contract_examples() -> None:
    assert not conflicts(key("a.py::Config", SH), key("a.py::Config.retries", EX))
    assert conflicts(key("a.py::Config", EX), key("a.py::Config.load", EX))
    assert not conflicts(key("a.py::Config", EX), key("a.py::Store", EX))
    assert conflicts(key("g.md#Reasons", EX), key("g.md#Reasons#Push", EX))


def test_a_whole_file_key_is_the_ancestor_of_every_scope() -> None:
    for scoped in ("a.py::A.b", "a.py::<imports>", "a.py::<module>"):
        assert conflicts(key("a.py", EX), key(scoped, SH))
        assert not conflicts(key("a.py", SH), key(scoped, EX))
    assert conflicts(key("g.md", EX), key("g.md#<preamble>", EX))


def test_pseudo_scopes_are_children_of_the_file_and_disjoint_from_symbols() -> None:
    assert not conflicts(key("a.py::<imports>", EX), key("a.py::A", EX))
    assert not conflicts(key("a.py::<imports>", EX), key("a.py::<module>", EX))
    assert conflicts(key("a.py::<imports>", EX), key("a.py::<imports>", SH))
    assert not conflicts(key("g.md#<preamble>", EX), key("g.md#H", EX))


def test_two_tasks_declaring_one_new_name_conflict_as_one_exclusive_key() -> None:
    assert conflicts(key("a.py::Config.retries", EX), key("a.py::Config.retries", EX))


def test_a_heading_index_of_one_names_the_bare_heading() -> None:
    assert conflicts(key("g.md#Notes[1]", EX), key("g.md#Notes", EX))
    assert not conflicts(key("g.md#Notes[1]", EX), key("g.md#Notes[2]", EX))
    assert conflicts(key("g.md#Notes[2]", EX), key("g.md#Notes[2]#Sub", EX))


def test_heading_ancestry_ignores_levels() -> None:
    assert conflicts(key("g.md#A", EX), key("g.md#A#C", SH))
    assert not conflicts(key("g.md#A#C", EX), key("g.md#C", EX))


def test_union_keys_gives_one_key_per_scope_with_both_modes_exclusive() -> None:
    union = union_keys(
        [key("a.py::A", SH), key("b.py", SH), key("a.py::A", EX), key("a.py::A", SH)]
    )
    assert union == [key("a.py::A", EX), key("b.py", SH)]
    assert union_keys([key("a.py::A", EX), key("a.py::A", SH)]) == [key("a.py::A", EX)]
    assert union_keys([]) == []
