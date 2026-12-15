"""`unlocated_keys` reads the keys of one task against the text of each file in the trees a claim
is located in: a scope that exists in any of them passes, an absent one passes only as a new child
its task may add."""

from collections.abc import Callable

from taskmanager.core.enums import LockType
from taskmanager.core.lockscope import LockKey, parse_key, unlocated_keys

PY = "import os\n\n\nclass Config:\n    slots = 1\n\n    def load(self) -> int:\n        return 1\n"
MD = "intro\n\n# Guide\n\n## Use\n\ntext\n\n## Many\n\na\n\n## Many\n\nb\n"


def exclusive(text: str) -> LockKey:
    return LockKey(parse_key(text), LockType.EXCLUSIVE)


def shared(text: str) -> LockKey:
    return LockKey(parse_key(text), LockType.SHARED)


def of(py: str = PY, md: str = MD, absent: bool = False) -> Callable[[str], str]:
    files = {} if absent else {"a.py": py, "g.md": md}
    return lambda path: files.get(path, "")


def test_a_scope_the_text_holds_passes_in_both_languages() -> None:
    held = [
        exclusive("a.py::Config.load"),
        exclusive("a.py::<imports>"),
        exclusive("g.md#Guide#Use"),
        exclusive("g.md#<preamble>"),
        exclusive("g.md#Guide#Many[2]"),
        exclusive("a.py"),
    ]

    assert unlocated_keys("T", held, of()) == []


def test_a_new_name_passes_under_a_parent_the_task_holds_in_either_mode() -> None:
    held = [
        exclusive("a.py::Config.retries"),
        shared("a.py::Config"),
        exclusive("a.py::top"),
        shared("a.py"),
        exclusive("g.md#Guide#Fresh"),
        exclusive("g.md#Guide"),
    ]

    assert unlocated_keys("T", held, of()) == []


def test_a_new_name_passes_under_an_exclusive_ancestor_of_its_parent() -> None:
    assert unlocated_keys("T", [exclusive("a.py::Config.x"), exclusive("a.py")], of()) == []
    assert (
        unlocated_keys("T", [exclusive("g.md#Guide#Use#Deep"), exclusive("g.md#Guide")], of()) == []
    )


def test_a_new_name_under_an_undeclared_parent_names_the_key_to_share() -> None:
    assert unlocated_keys("T", [exclusive("a.py::Config.retries")], of()) == [
        (
            "T: a.py::Config.retries is new in a.py and its parent is not declared: add "
            "a.py::Config to shared_files"
        )
    ]
    assert unlocated_keys("T", [exclusive("g.md#Guide#Fresh")], of()) == [
        (
            "T: g.md#Guide#Fresh is new in g.md and its parent is not declared: add g.md#Guide to "
            "shared_files"
        )
    ]
    assert unlocated_keys("T", [exclusive("a.py::top")], of()) == [
        "T: a.py::top is new in a.py and its parent is not declared: add a.py to shared_files"
    ]


def test_a_shared_key_at_the_parent_of_another_depth_does_not_cover_a_grandchild() -> None:
    held = [exclusive("a.py::Config.sub.go"), shared("a.py::Config")]

    assert unlocated_keys("T", held, of()) == [
        (
            "T: a.py::Config.sub.go names nothing in a.py: its nearest existing ancestor is "
            "a.py::Config; declare the missing scopes with tm task update T --set "
            "declared_files=[...]"
        )
    ]


def test_a_missing_parent_the_same_task_declares_exclusive_passes_its_child() -> None:
    held = [exclusive("a.py::Config.sub.go"), exclusive("a.py::Config.sub"), shared("a.py::Config")]

    assert unlocated_keys("T", held, of()) == []


def test_a_key_in_a_missing_class_names_the_file_as_its_nearest_ancestor() -> None:
    assert unlocated_keys("T", [exclusive("a.py::Gone.deep")], of()) == [
        (
            "T: a.py::Gone.deep names nothing in a.py: its nearest existing ancestor is a.py; "
            "declare the missing scopes with tm task update T --set declared_files=[...]"
        )
    ]
    assert unlocated_keys("T", [exclusive("g.md#Guide#Gone#Deeper")], of()) == [
        (
            "T: g.md#Guide#Gone#Deeper names nothing in g.md: its nearest existing ancestor is "
            "g.md#Guide; declare the missing scopes with tm task update T --set "
            "declared_files=[...]"
        )
    ]


def test_a_bare_heading_that_names_several_lists_each_indexed_form() -> None:
    assert unlocated_keys("T", [exclusive("g.md#Guide#Many")], of()) == [
        "T: g.md#Guide#Many names 2 headings of one text in g.md: write one of Many[1], Many[2]"
    ]
    assert (
        unlocated_keys("T", [exclusive("g.md#Guide#Many[1]"), exclusive("g.md#Guide#Use")], of())
        == []
    )


def test_a_file_that_is_not_there_refuses_a_scoped_key_unless_the_task_declares_it_whole() -> None:
    assert unlocated_keys("T", [exclusive("a.py::f")], of(absent=True)) == [
        (
            "T: a.py is not there at its branch's base: declare a.py whole with tm task update T "
            "--set declared_files=[...]"
        )
    ]
    assert unlocated_keys("T", [exclusive("a.py::f"), exclusive("a.py")], of(absent=True)) == []
    assert unlocated_keys("T", [exclusive("a.py::f"), shared("a.py")], of(absent=True)) != []


def test_a_python_file_that_does_not_parse_asks_for_the_whole_file() -> None:
    [refusal] = unlocated_keys("T", [exclusive("a.py::f")], of(py="def f(:\n"))

    assert refusal.startswith("T: a.py does not parse at its branch's base (")
    assert "declare a.py whole with tm task update T --set declared_files=[...]" in refusal


def test_whole_file_keys_and_other_files_are_never_located() -> None:
    assert unlocated_keys("T", [exclusive("a.py"), exclusive("src/")], lambda path: "") == []


def test_a_key_passes_when_any_tree_locates_it() -> None:
    gone = of(py="class Other:\n    pass\n")
    held = [exclusive("a.py::Config.load"), exclusive("a.py::Missing.method")]

    refusals = unlocated_keys("T", held, gone, of())

    assert len(refusals) == 1
    assert "a.py::Missing.method" in refusals[0]
