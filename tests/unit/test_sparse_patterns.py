import re
from typing import Any

import pytest

from taskmanager.engine.sparse import SparseValueError, check_directory, fill

KEY = ["cobertura/{alvo}"]


def test_a_placeholder_takes_the_nearest_value_up_the_node_chain() -> None:
    spec = ("S", {"alvo": "A"})

    assert fill(KEY, [("T", {}), spec]) == ("cobertura/A",)
    assert fill(KEY, [("T", {"alvo": "B"}), spec]) == ("cobertura/B",)


def test_a_list_value_gives_one_directory_per_item_and_two_placeholders_their_product() -> None:
    chain = [("T", {"alvo": ["A", 2], "fase": ["x", "y"]})]

    assert fill(KEY, chain) == ("cobertura/A", "cobertura/2")
    assert fill(["{alvo}/{fase}/{alvo}"], chain) == ("A/x/A", "A/y/A", "2/x/2", "2/y/2")


def test_an_entry_whose_key_no_node_holds_is_dropped_and_the_rest_stay() -> None:
    assert fill(["x", *KEY], [("T", {})]) == ("x",)
    assert fill(KEY, [("T", {})]) == ()
    assert fill(KEY, [("T", {"alvo": None}), ("S", {"alvo": "A"})]) == ()
    assert fill(["x", "x", "{a}/{b}"], [("T", {"a": "1"})]) == ("x",)


@pytest.mark.parametrize(
    "value",
    ["", "a/b", "..", ".", "*", "!x", "a b", "ção", '"x', "x\n", "{y}", {}, True, [], ["a", None]],
)
def test_a_value_that_is_not_one_directory_name_is_refused_naming_node_key_and_value(
    value: Any,
) -> None:
    with pytest.raises(SparseValueError) as refused:
        fill(KEY, [("T1", {"alvo": value})])

    assert str(refused.value) == f"sparse: T1's alvo = {value!r} is not one directory name"


@pytest.mark.parametrize("entry", ["cobertura/{alvo}", "a", "a.b/c_d-e", "{x}{y}/z", "..a"])
def test_a_cone_directory_is_kept(entry: str) -> None:
    assert check_directory(entry) == entry


@pytest.mark.parametrize(
    ("entry", "rule"),
    [
        ("", "it is empty"),
        ("/x", "it starts or ends with '/'"),
        ("x/", "it starts or ends with '/'"),
        ("a//b", "it starts or ends with '/'"),
        ("a/../b", "a segment is '.' or '..'"),
        ("./a", "a segment is '.' or '..'"),
        ("a/*", "a segment holds a character"),
        ("!x", "a segment holds a character"),
        ("a b", "a segment holds a character"),
        ("a/{alvo", "a segment holds a character"),
        ("a/{}", "a segment holds a character"),
    ],
)
def test_an_entry_that_is_not_a_cone_directory_is_refused_with_its_rule(
    entry: str, rule: str
) -> None:
    with pytest.raises(ValueError, match=re.escape(f"'{entry}' is not a cone directory: {rule}")):
        check_directory(entry)
