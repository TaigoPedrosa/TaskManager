from taskmanager.core.enums import LockType
from taskmanager.core.lockscope import LockKey, Refusal, check_diff, parse_key

EX = LockType.EXCLUSIVE
SH = LockType.SHARED


def keys(*items: tuple[str, LockType]) -> list[LockKey]:
    return [LockKey(parse_key(text), mode) for text, mode in items]


def diff(path: str, *hunks: str, new: str | None = None) -> str:
    return (
        f"diff --git a/{path} b/{new or path}\nindex 1111111..2222222 100644\n--- a/{path}\n+++ b/{new or path}\n"
        + "".join(hunks)
    )


CONFIG = "import os\n\n\nclass Config:\n    host: str = 'x'\n\n    def load(self):\n        return 1\n\n\ndef other():\n    return 2\n"


def test_a_new_field_under_a_shared_class_passes_with_its_own_exclusive_key() -> None:
    tip = CONFIG.replace("    host: str = 'x'\n", "    host: str = 'x'\n    retries: int = 3\n")
    text = diff("a.py", "@@ -5,0 +6 @@\n+    retries: int = 3\n")
    held = keys(("a.py::Config", SH), ("a.py::Config.retries", EX))
    assert check_diff(held, text, {"a.py": CONFIG}, {"a.py": tip}) == []


def test_a_new_method_under_a_shared_class_passes_without_naming_it() -> None:
    tip = CONFIG.replace(
        "    def load(self):", "    def save(self):\n        return 0\n\n    def load(self):"
    )
    text = diff("a.py", "@@ -6,0 +7,3 @@\n+    def save(self):\n+        return 0\n+\n")
    assert check_diff(keys(("a.py::Config", SH)), text, {"a.py": CONFIG}, {"a.py": tip}) == []


def test_a_changed_line_under_a_shared_key_refuses_with_its_scope() -> None:
    tip = CONFIG.replace("return 1", "return 3")
    text = diff("a.py", "@@ -8 +8 @@\n-        return 1\n+        return 3\n")
    found = check_diff(keys(("a.py::Config", SH)), text, {"a.py": CONFIG}, {"a.py": tip})
    assert found == [
        Refusal("a.py", 8, 8, ("Config", "load"), "old"),
        Refusal("a.py", 8, 8, ("Config", "load"), "new"),
    ]
    assert found[0].key == "a.py::Config.load"


def test_an_exclusive_symbol_key_allows_changes_inside_it_and_refuses_outside() -> None:
    tip = CONFIG.replace("return 1", "return 3").replace("return 2", "return 4")
    text = diff(
        "a.py",
        "@@ -8 +8 @@\n-        return 1\n+        return 3\n",
        "@@ -12 +12 @@\n-    return 2\n+    return 4\n",
    )
    found = check_diff(keys(("a.py::Config", EX)), text, {"a.py": CONFIG}, {"a.py": tip})
    assert [(r.first, r.scope, r.side) for r in found] == [
        (12, ("other",), "old"),
        (12, ("other",), "new"),
    ]


def test_a_deleted_symbol_takes_its_attached_lines() -> None:
    base = "import os\n\n# about f\ndef f():\n    pass\n\n\ndef g():\n    pass\n"
    tip = "import os\n\n\ndef g():\n    pass\n"
    text = diff("a.py", "@@ -3,4 +2,0 @@\n-# about f\n-def f():\n-    pass\n-\n")
    assert check_diff(keys(("a.py::f", EX)), text, {"a.py": base}, {"a.py": tip}) == []


def test_deleting_a_comment_above_a_symbol_needs_that_symbol() -> None:
    base = "# about f\ndef f():\n    pass\n"
    text = diff("a.py", "@@ -1 +0,0 @@\n-# about f\n")
    found = check_diff(
        keys(("a.py::g", EX)), text, {"a.py": base}, {"a.py": "def f():\n    pass\n"}
    )
    assert [(r.first, r.scope) for r in found] == [(1, ("f",))]


BASE_IMPORTS = "import os\nimport sys\n\n\ndef f():\n    return sys.argv\n"
TIP_IMPORTS = "import sys\n\n\ndef f():\n    return sys.argv\n"
DROP_OS = "@@ -1 +0,0 @@\n-import os\n"


def test_an_unused_import_deletion_passes_with_an_exclusive_symbol_key_in_the_file() -> None:
    text = diff("a.py", DROP_OS)
    base, tip = {"a.py": BASE_IMPORTS}, {"a.py": TIP_IMPORTS}
    assert check_diff(keys(("a.py::f", EX)), text, base, tip) == []


def test_an_unused_import_deletion_refuses_without_an_exclusive_symbol_key() -> None:
    text = diff("a.py", DROP_OS)
    base, tip = {"a.py": BASE_IMPORTS}, {"a.py": TIP_IMPORTS}
    found = check_diff(keys(("a.py::f", SH)), text, base, tip)
    assert [(r.first, r.scope) for r in found] == [(1, ("<imports>",))]


def test_an_import_deletion_refuses_while_its_name_is_still_used() -> None:
    base = "import os\nimport sys\n\n\ndef f():\n    return os.sep\n"
    tip = "import sys\n\n\ndef f():\n    return os.sep\n"
    found = check_diff(keys(("a.py::f", EX)), diff("a.py", DROP_OS), {"a.py": base}, {"a.py": tip})
    assert [r.scope for r in found] == [("<imports>",)]


def test_an_exclusive_imports_key_allows_any_import_change() -> None:
    base, tip = {"a.py": BASE_IMPORTS}, {"a.py": TIP_IMPORTS}
    assert check_diff(keys(("a.py::<imports>", EX)), diff("a.py", DROP_OS), base, tip) == []


def test_a_shared_imports_key_allows_new_import_lines_only() -> None:
    tip = BASE_IMPORTS.replace("import sys\n", "import sys\nimport re\n")
    added = diff("a.py", "@@ -2,0 +3 @@\n+import re\n")
    assert (
        check_diff(keys(("a.py::<imports>", SH)), added, {"a.py": BASE_IMPORTS}, {"a.py": tip})
        == []
    )
    changed = diff("a.py", "@@ -2 +2 @@\n-import sys\n+import re\n")
    tip = BASE_IMPORTS.replace("import sys\n", "import re\n")
    found = check_diff(
        keys(("a.py::<imports>", SH)), changed, {"a.py": BASE_IMPORTS}, {"a.py": tip}
    )
    assert [r.side for r in found] == ["old"]


def test_a_whole_file_shared_key_adds_top_level_symbols_and_imports() -> None:
    tip = BASE_IMPORTS + "\n\ndef h():\n    pass\n"
    added = diff("a.py", "@@ -6,0 +7,4 @@\n+\n+\n+def h():\n+    pass\n")
    assert check_diff(keys(("a.py", SH)), added, {"a.py": BASE_IMPORTS}, {"a.py": tip}) == []


def test_module_level_lines_are_never_a_new_child() -> None:
    tip = BASE_IMPORTS + "print(1)\n"
    added = diff("a.py", "@@ -6,0 +7 @@\n+print(1)\n")
    found = check_diff(keys(("a.py", SH)), added, {"a.py": BASE_IMPORTS}, {"a.py": tip})
    assert [r.scope for r in found] == [("<module>",)]


def test_blank_only_hunks_pass() -> None:
    tip = CONFIG.replace("\n\n\ndef other", "\n\n\n\ndef other")
    added = diff("a.py", "@@ -9,0 +10 @@\n+\n")
    assert check_diff(keys(("a.py::Config.load", EX)), added, {"a.py": CONFIG}, {"a.py": tip}) == []


def test_a_whole_file_exclusive_key_passes_everything_even_a_broken_file() -> None:
    text = diff("a.py", "@@ -1 +1 @@\n-x\n+def (:\n")
    assert check_diff(keys(("a.py", EX)), text, {"a.py": "x\n"}, {"a.py": "def (:\n"}) == []


def test_python_that_does_not_parse_refuses_and_asks_for_the_file_key() -> None:
    text = diff("a.py", "@@ -1 +1 @@\n-x = 1\n+def (:\n")
    found = check_diff(keys(("a.py::x", EX)), text, {"a.py": "x = 1\n"}, {"a.py": "def (:\n"})
    assert len(found) == 1
    assert found[0].parse_error
    assert found[0].path == "a.py"
    assert found[0].key == "a.py"


def test_a_base_that_does_not_parse_refuses_too() -> None:
    text = diff("a.py", "@@ -1 +1 @@\n-def (:\n+x = 1\n")
    found = check_diff(keys(("a.py::x", EX)), text, {"a.py": "def (:\n"}, {"a.py": "x = 1\n"})
    assert [r.parse_error is not None for r in found] == [True]


def test_a_keyed_path_without_its_text_refuses_instead_of_passing() -> None:
    text = diff("a.py", "@@ -1 +1 @@\n-x = 1\n+x = 2\n")
    for base, tip, side in (({}, {"a.py": "x = 2\n"}, "old"), ({"a.py": "x = 1\n"}, {}, "new")):
        found = check_diff(keys(("a.py::y", EX)), text, base, tip)
        assert [(r.path, r.side) for r in found] == [("a.py", side)]
        assert found[0].parse_error


def test_a_base_that_does_not_parse_names_the_base_side() -> None:
    text = diff("a.py", "@@ -1 +1 @@\n-def (:\n+x = 1\n")
    found = check_diff(keys(("a.py::x", EX)), text, {"a.py": "def (:\n"}, {"a.py": "x = 1\n"})
    assert [r.side for r in found] == ["old"]


MD = "intro\n\n# Reasons\n\nwhy\n\n## Push\n\nfirst\n\n## Pull\n\nsecond\n\n# Other\n\nend\n"


def test_an_exclusive_heading_covers_its_subheadings_and_not_its_siblings() -> None:
    tip = MD.replace("first", "FIRST").replace("end", "END")
    text = diff("g.md", "@@ -9 +9 @@\n-first\n+FIRST\n", "@@ -17 +17 @@\n-end\n+END\n")
    found = check_diff(keys(("g.md#Reasons", EX)), text, {"g.md": MD}, {"g.md": tip})
    assert [(r.first, r.scope, r.side) for r in found] == [
        (17, ("Other",), "old"),
        (17, ("Other",), "new"),
    ]
    assert found[0].key == "g.md#Other"


def test_a_new_sub_heading_passes_under_a_shared_heading() -> None:
    tip = MD.replace("# Other", "## New\n\nbody\n\n# Other")
    added = diff("g.md", "@@ -14,0 +15,4 @@\n+## New\n+\n+body\n+\n")
    assert check_diff(keys(("g.md#Reasons", SH)), added, {"g.md": MD}, {"g.md": tip}) == []


def test_a_changed_heading_body_refuses_under_a_shared_heading() -> None:
    tip = MD.replace("first", "FIRST")
    text = diff("g.md", "@@ -9 +9 @@\n-first\n+FIRST\n")
    found = check_diff(keys(("g.md#Reasons", SH)), text, {"g.md": MD}, {"g.md": tip})
    assert [r.scope for r in found] == [("Reasons", "Push"), ("Reasons", "Push")]


def test_the_preamble_key_covers_the_lines_before_the_first_heading() -> None:
    tip = MD.replace("intro", "INTRO")
    text = diff("g.md", "@@ -1 +1 @@\n-intro\n+INTRO\n")
    assert check_diff(keys(("g.md#<preamble>", EX)), text, {"g.md": MD}, {"g.md": tip}) == []


def test_a_bare_key_names_the_first_of_unique_siblings_by_its_indexed_form() -> None:
    base = "# A\none\n# A\ntwo\n"
    tip = "# A\nONE\n# A\ntwo\n"
    text = diff("g.md", "@@ -2 +2 @@\n-one\n+ONE\n")
    assert check_diff(keys(("g.md#A[1]", EX)), text, {"g.md": base}, {"g.md": tip}) == []
    found = check_diff(keys(("g.md#A[2]", EX)), text, {"g.md": base}, {"g.md": tip})
    assert [r.scope for r in found] == [("A[1]",), ("A[1]",)]


def test_a_text_file_with_only_a_shared_key_refuses_every_change() -> None:
    text = diff("notes.txt", "@@ -1 +1 @@\n-a\n+b\n")
    found = check_diff(keys(("notes.txt", SH)), text, {"notes.txt": "a\n"}, {"notes.txt": "b\n"})
    assert [(r.scope, r.side) for r in found] == [((), "old"), ((), "new")]
    assert found[0].key == "notes.txt"


def test_files_without_a_key_are_not_this_checks() -> None:
    text = diff("b.py", "@@ -1 +1 @@\n-a\n+b\n")
    assert check_diff(keys(("a.py", SH)), text, {"b.py": "a\n"}, {"b.py": "b\n"}) == []


def test_a_deleted_line_that_looks_like_a_file_header_stays_in_its_hunk() -> None:
    base = "# x\n-- y\nz = 1\n"
    text = diff("a.py", "@@ -2 +1,0 @@\n--- y\n", new=None)
    found = check_diff(keys(("a.py::z", EX)), text, {"a.py": base}, {"a.py": "# x\nz = 1\n"})
    assert [r.first for r in found] == [2]


def test_a_new_file_has_no_base_so_its_symbols_are_new_children() -> None:
    created = (
        "diff --git a/n.py b/n.py\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1,2 @@\n+x = 1\n+print(x)\n"
    )
    found = check_diff(keys(("n.py", SH)), created, {}, {"n.py": "x = 1\nprint(x)\n"})
    assert [(r.first, r.scope) for r in found] == [(2, ("<module>",))]


def test_a_rename_checks_each_side_under_its_own_path() -> None:
    renamed = "diff --git a/o.py b/p.py\n--- a/o.py\n+++ b/p.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    held = keys(("o.py::x", EX), ("p.py::x", EX))
    assert check_diff(held, renamed, {"o.py": "x = 1\n"}, {"p.py": "x = 2\n"}) == []
    only_old = keys(("o.py::x", EX), ("p.py::y", EX))
    found = check_diff(only_old, renamed, {"o.py": "x = 1\n"}, {"p.py": "x = 2\n"})
    assert [(r.path, r.side) for r in found] == [("p.py", "new")]


def test_consecutive_changed_lines_in_one_scope_make_one_refusal_and_a_diff_may_omit_git_headers() -> (
    None
):
    base = "def f():\n    a = 1\n    b = 2\n\n\ndef g():\n    c = 3\n"
    tip = "def f():\n    a = 4\n    b = 5\n\n\ndef g():\n    c = 6\n"
    plain = (
        "--- a/a.py\n+++ b/a.py\n@@ -2,2 +2,2 @@\n-    a = 1\n-    b = 2\n\\ No newline at end of file\n+    a = 4\n+    b = 5\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-q\n+r\n"
    )
    found = check_diff(keys(("a.py::g", EX)), plain, {"a.py": base}, {"a.py": tip})
    assert [(r.first, r.last, r.side) for r in found] == [(2, 3, "old"), (2, 3, "new")]


def test_an_empty_diff_and_a_deleted_file_with_its_whole_key() -> None:
    assert check_diff(keys(("a.py", SH)), "", {}, {}) == []
    gone = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
    assert check_diff(keys(("a.py::x", EX)), gone, {"a.py": "x = 1\n"}, {}) == []


def test_a_new_import_needs_an_imports_or_whole_file_key() -> None:
    tip = BASE_IMPORTS.replace("import sys\n", "import sys\nimport re\n")
    added = diff("a.py", "@@ -2,0 +3 @@\n+import re\n")
    found = check_diff(keys(("a.py::f", SH)), added, {"a.py": BASE_IMPORTS}, {"a.py": tip})
    assert [r.scope for r in found] == [("<imports>",)]


def test_a_marker_line_and_an_added_line_that_looks_like_a_header_stay_in_their_hunk() -> None:
    text = "--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n-x = 1\n\\ No newline at end of file\n+x = 2\n+++ b\n"
    found = check_diff(keys(("a.py::x", EX)), text, {"a.py": "x = 1\n"}, {"a.py": "x = 2\n++ b\n"})
    assert [(r.first, r.scope, r.side) for r in found] == [(2, ("<module>",), "new")]
