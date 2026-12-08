"""Which names a module re-exports and which of them the code under src/ and plugin/ takes from it."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "taskmanager"
_TREES = ("src", "plugin")


def _file_of(module: str) -> Path:
    base = ROOT / "src" / Path(*module.split("."))
    return base / "__init__.py" if base.is_dir() else base.with_suffix(".py")


def _is_internal(module: str | None) -> bool:
    return module is not None and (module == PACKAGE or module.startswith(f"{PACKAGE}."))


def _imported_names(tree: ast.Module) -> set[str]:
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and _is_internal(node.module):
            bound.update(a.asname or a.name for a in node.names)
        elif isinstance(node, ast.Import):
            bound.update(a.asname for a in node.names if a.asname and _is_internal(a.name))
    return bound


def _defined_names(tree: ast.Module) -> set[str]:
    defined: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            defined.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    return defined


def _read_names(tree: ast.Module) -> set[str]:
    skipped: set[int] = set()
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom) or (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
        ):
            skipped.update(id(n) for n in ast.walk(node))
    return {
        node.id for node in ast.walk(tree) if id(node) not in skipped and isinstance(node, ast.Name)
    }


def reexports(module: str) -> set[str]:
    """Names `module` imports from another taskmanager module and neither reads nor defines."""
    tree = ast.parse(_file_of(module).read_text())
    return _imported_names(tree) - _read_names(tree) - _defined_names(tree)


def _dotted(node: ast.expr) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join([node.id, *reversed(parts)])
    return None


def _names_taken_from(tree: ast.Module, module: str) -> set[str]:
    parent, _, leaf = module.rpartition(".")
    handles = {module}
    taken: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == module:
                taken.update(a.name for a in node.names)
            elif node.module == parent:
                handles.update(a.asname or a.name for a in node.names if a.name == leaf)
        elif isinstance(node, ast.Import):
            handles.update(a.asname for a in node.names if a.asname and a.name == module)
    pattern = re.compile(rf"{re.escape(module)}[.:]([A-Za-z_]\w*)")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _dotted(node.value) in handles:
            taken.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            taken.update(pattern.findall(node.value))
    return taken


def imported_through(module: str) -> set[str]:
    """Every name a file under src/ or plugin/ takes from `module`."""
    taken: set[str] = set()
    for tree_root in _TREES:
        for path in sorted((ROOT / tree_root).rglob("*.py")):
            taken |= _names_taken_from(ast.parse(path.read_text()), module)
    return taken
