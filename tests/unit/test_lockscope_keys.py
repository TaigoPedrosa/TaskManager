from dataclasses import dataclass

import pytest

from taskmanager.core.enums import LockType, VerificationType
from taskmanager.core.lockscope import (
    LockKey,
    LockKeyError,
    ScopeKey,
    declared_keys,
    declared_paths,
    heading_index,
    parse_key,
)

EXCLUSIVE = LockType.EXCLUSIVE
SHARED = LockType.SHARED


@dataclass
class Check:
    verification_type: VerificationType
    target_path: str | None


@pytest.mark.parametrize(
    ("text", "kind", "scope"),
    [
        ("src/a.py", "file", ()),
        ("README", "file", ()),
        ("src/a.py::Config", "symbol", ("Config",)),
        ("src/a.py::Config.retries", "symbol", ("Config", "retries")),
        ("src/a.pyi::A.b.c", "symbol", ("A", "b", "c")),
        ("src/a.py::<imports>", "pseudo", ("<imports>",)),
        ("src/a.py::<module>", "pseudo", ("<module>",)),
        ("g.md#Reasons", "heading", ("Reasons",)),
        ("g.md#Reasons#Push", "heading", ("Reasons", "Push")),
        ("docs/g.markdown#A#C", "heading", ("A", "C")),
        ("g.md#Notes[2]", "heading", ("Notes[2]",)),
        ("g.md#<preamble>", "pseudo", ("<preamble>",)),
        (r"g.md#C\#", "heading", ("C#",)),
        (r"g.md#back\\slash", "heading", ("back\\slash",)),
        ("g.md#a/b", "heading", ("a/b",)),
        (r"dir\#x/g.md#H", "heading", ("H",)),
        (r"dir\#x/a.py::f", "symbol", ("f",)),
        ("dir/a::b.py::f", "symbol", ("f",)),
    ],
)
def test_parse_key_reads_each_form_and_str_gives_it_back(
    text: str, kind: str, scope: tuple[str, ...]
) -> None:
    key = parse_key(text)
    assert (key.kind, key.scope) == (kind, scope)
    assert str(key) == text


def test_a_path_with_an_escaped_hash_parses_to_the_literal_path() -> None:
    assert parse_key(r"dir\#x/g.md#H").path == "dir#x/g.md"


def test_heading_text_is_trimmed_of_spaces_and_closing_hashes() -> None:
    assert parse_key(r"g.md# Reasons \#\#").scope == ("Reasons",)
    assert parse_key("g.md#Reasons ").scope == ("Reasons",)
    assert str(parse_key("g.md#  Reasons  ")) == "g.md#Reasons"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "#H",
        "/etc/a.py",
        "../a.py",
        "a/../b.py",
        "a//b.py",
        "./a.py",
        "src/*.py",
        "src/a?.py",
        "src/[ab].py",
        "a.txt::X",
        "a.txt#H",
        "a.py#H",
        "g.md::X",
        "a.py::",
        "g.md#",
        "g.md#A#",
        "g.md#  ",
        "a.py::<other>",
        "g.md#<other>",
        "a.py::Config.",
        "a.py::Con fig",
        "a.py::1x",
        "g.md#Notes[0]",
        "g.md#a\\b",
        "a#b.py::X",
    ],
)
def test_parse_key_refuses_each_refused_form_naming_the_key_and_the_forms(text: str) -> None:
    with pytest.raises(LockKeyError) as raised:
        parse_key(text)
    assert repr(text) in str(raised.value)
    assert "<path>::<imports>" in str(raised.value)


def test_heading_index_splits_the_suffix() -> None:
    assert heading_index("Notes[2]") == ("Notes", 2)
    assert heading_index("Notes") == ("Notes", None)


def test_declared_files_are_exclusive_and_shared_files_are_shared() -> None:
    keys = declared_keys(
        {"declared_files": ["a.py::A", "b.py"], "shared_files": ["a.py::B", "g.md#H"]}, []
    )
    assert keys == [
        LockKey(parse_key("a.py::A"), EXCLUSIVE),
        LockKey(parse_key("b.py"), EXCLUSIVE),
        LockKey(parse_key("a.py::B"), SHARED),
        LockKey(parse_key("g.md#H"), SHARED),
    ]


def test_a_verification_path_adds_a_whole_file_key_unless_a_declared_key_names_the_file() -> None:
    checks = [
        Check(VerificationType.FILE_EXISTS, "new.py"),
        Check(VerificationType.FILE_ABSENT, "gone.py"),
        Check(VerificationType.FILE_CONTAINS, "a.py"),
        Check(VerificationType.TEST_COMMAND, "label"),
        Check(VerificationType.FILE_EXISTS, None),
    ]
    keys = declared_keys({"declared_files": ["a.py::A"]}, checks)
    assert [(str(k.key), k.mode) for k in keys] == [
        ("a.py::A", EXCLUSIVE),
        ("new.py", EXCLUSIVE),
        ("gone.py", EXCLUSIVE),
    ]


def test_a_verification_path_with_a_hash_is_escaped_into_a_key() -> None:
    keys = declared_keys({}, [Check(VerificationType.FILE_EXISTS, "d#x/a.py")])
    assert keys[0].key.path == "d#x/a.py"


@pytest.mark.parametrize(
    "frontmatter",
    [
        {"declared_files": "a.py"},
        {"declared_files": {"a.py": 1}},
        {"declared_files": [1]},
        {"shared_files": "a.py"},
        {"files": ["a.py"]},
        {"declared_files": ["a.py::A"], "shared_files": ["a.py::A"]},
        {"declared_files": ["a.py"], "shared_files": ["a.py::A"]},
        {"declared_files": ["/abs.py"]},
    ],
)
def test_declared_keys_refuses_every_other_shape(frontmatter: dict[str, object]) -> None:
    with pytest.raises(LockKeyError):
        declared_keys(frontmatter, [])


def test_declared_keys_reads_nothing_when_nothing_is_declared() -> None:
    assert declared_keys({}, []) == []
    assert declared_keys({"declared_files": None}, []) == []


def test_a_key_repeated_in_one_list_counts_once() -> None:
    assert len(declared_keys({"declared_files": ["a.py", "a.py"]}, [])) == 1


def test_a_shared_key_in_a_file_with_an_exclusive_symbol_is_allowed() -> None:
    keys = declared_keys({"declared_files": ["a.py::A"], "shared_files": ["a.py"]}, [])
    assert len(keys) == 2


def test_declared_paths_gives_each_path_once_in_first_seen_order() -> None:
    keys = declared_keys({"declared_files": ["b.py::X", "a.py", "b.py::Y"]}, [])
    assert declared_paths(keys) == ["b.py", "a.py"]


def test_scope_key_is_hashable_and_equal_by_value() -> None:
    assert parse_key("a.py::A") == ScopeKey("a.py", "symbol", ("A",))
    assert len({parse_key("a.py::A"), parse_key("a.py::A")}) == 1
