import pytest

from taskmanager.core.lockscope import Span, locate_markdown, locate_python


def spans(text: str) -> dict[tuple[str, ...], tuple[int, int]]:
    return {s.scope: (s.first, s.last) for s in locate_python(text)}


def test_a_decorated_function_starts_at_its_first_decorator() -> None:
    text = "import os\n\n@a\n@b(1)\ndef f():\n    return 1\n"
    assert spans(text)[("f",)] == (2, 6)


def test_the_comments_and_blanks_above_a_symbol_belong_to_it() -> None:
    text = "x = 1\n\n# why\n\ndef f():\n    pass\n"
    found = spans(text)
    assert found[("f",)] == (2, 6)
    assert found[("x",)] == (1, 1)


def test_a_comment_after_code_does_not_attach_to_the_previous_line() -> None:
    text = "def f():\n    pass\n# note\ndef g():\n    pass\n"
    found = spans(text)
    assert found[("f",)] == (1, 2)
    assert found[("g",)] == (3, 5)


def test_a_property_joins_its_setter_and_deleter_into_one_symbol() -> None:
    text = (
        "class C:\n"
        "    @property\n"
        "    def x(self): ...\n"
        "    @x.setter\n"
        "    def x(self, v): ...\n"
        "    @x.deleter\n"
        "    def x(self): ...\n"
        "    def y(self): ...\n"
    )
    found = spans(text)
    assert found[("C", "x")] == (2, 7)
    assert found[("C", "y")] == (8, 8)
    assert found[("C",)] == (1, 8)


def test_overloads_join_their_implementation() -> None:
    text = (
        "from typing import overload\n"
        "@overload\n"
        "def f(a: int) -> int: ...\n"
        "@overload\n"
        "def f(a: str) -> str: ...\n"
        "def f(a): return a\n"
    )
    assert spans(text)[("f",)] == (2, 6)


def test_a_name_assigned_twice_is_one_symbol_whose_gap_belongs_to_the_symbol_between() -> None:
    text = "x = 1\ndef f():\n    pass\nx = 2\n"
    located = {s.scope: s for s in locate_python(text)}
    assert (located[("x",)].first, located[("x",)].last) == (1, 4)
    assert located[("x",)].ranges == ((1, 1), (4, 4))
    assert located[("f",)].ranges == ((2, 3),)


def test_class_level_and_annotated_names_are_symbols() -> None:
    text = "class C:\n    slots: int = 4\n    a, b = 1, 2\n"
    found = spans(text)
    assert found[("C", "slots")] == (2, 2)
    assert found[("C", "a")] == (3, 3)
    assert found[("C", "b")] == (3, 3)


def test_async_functions_and_nested_classes_are_symbols() -> None:
    text = "class C:\n    class Meta:\n        z = 1\n    async def run(self):\n        pass\n"
    found = spans(text)
    assert found[("C", "Meta", "z")] == (3, 3)
    assert found[("C", "run")] == (4, 5)


def test_a_function_body_holds_no_symbols() -> None:
    assert ("f", "inner") not in spans("def f():\n    def inner(): ...\n    k = 1\n")


def test_imports_cover_plain_statements_and_import_only_if_and_try() -> None:
    text = (
        "import os\n"
        "if TYPE_CHECKING:\n"
        "    from a import B\n"
        "try:\n"
        "    import c\n"
        "except ImportError:\n"
        "    import d\n"
        "def f(): ...\n"
    )
    located = {s.scope: s for s in locate_python(text)}
    assert located[("<imports>",)].ranges == ((1, 7),)
    assert ("<module>",) not in located


def test_a_try_with_a_non_import_statement_is_module_code() -> None:
    text = "try:\n    import c\nexcept ImportError:\n    c = None\nif A:\n    def g(): ...\n"
    located = {s.scope: s for s in locate_python(text)}
    assert ("<imports>",) not in located
    assert located[("<module>",)].ranges == ((1, 6),)
    assert ("g",) not in located


def test_the_docstring_and_bare_expressions_are_module_lines() -> None:
    text = '"""Doc."""\nimport os\nprint(1)\ndef f(): ...\n'
    located = {s.scope: s for s in locate_python(text)}
    assert located[("<module>",)].ranges == ((1, 1), (3, 3))
    assert located[("<imports>",)] == Span(("<imports>",), 2, 2)


def test_python_that_does_not_parse_raises() -> None:
    with pytest.raises(SyntaxError):
        locate_python("def f(:\n")


def md(text: str) -> dict[tuple[str, ...], tuple[int, int]]:
    return {s.scope: (s.first, s.last) for s in locate_markdown(text)}


def test_a_heading_runs_to_the_next_heading_of_its_level_or_higher() -> None:
    text = "intro\n# A\nbody\n## B\nx\n## C\ny\n# D\nz\n"
    found = md(text)
    assert found[("<preamble>",)] == (1, 1)
    assert found[("A",)] == (2, 7)
    assert found[("A", "B")] == (4, 5)
    assert found[("A", "C")] == (6, 7)
    assert found[("D",)] == (8, 9)


def test_a_skipped_level_still_nests_under_the_heading_above() -> None:
    found = md("# A\n### C\ntext\n## B\n")
    assert found[("A", "C")] == (2, 3)
    assert found[("A", "B")] == (4, 4)


def test_duplicate_sibling_headings_are_indexed_and_unique_ones_are_not() -> None:
    found = md("# A\n## Same\n## Same\n# B\n## Same\n")
    assert found[("A", "Same[1]")] == (2, 2)
    assert found[("A", "Same[2]")] == (3, 3)
    assert found[("B", "Same")] == (5, 5)


def test_closing_hashes_and_inner_hashes_in_heading_text() -> None:
    found = md("# C# notes ##\n#nospace\n#\n")
    assert ("C# notes",) in found
    assert ("nospace",) not in found


def test_fenced_blocks_and_setext_lines_are_not_headings() -> None:
    text = "# A\n```\n# not\n```\n~~~~\n## nor\n~~~~\nTitle\n=====\n## B\n"
    found = md(text)
    assert set(found) == {("A",), ("A", "B")}
    assert found[("A",)] == (1, 10)


def test_a_file_with_no_heading_is_all_preamble_and_a_leading_heading_has_none() -> None:
    assert md("just text\n") == {("<preamble>",): (1, 1)}
    assert ("<preamble>",) not in md("# A\n")


def test_a_starred_target_and_a_text_without_a_final_newline() -> None:
    found = spans("*a, b = [1, 2]\nd['k'] = 1")
    assert found[("a",)] == (1, 1)
    assert ("d",) not in found
