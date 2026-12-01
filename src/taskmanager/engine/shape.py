"""The shape of a spec's open work: how deep its tasks queue behind each other and how many can
run at each depth."""

from dataclasses import dataclass
from functools import cache

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import SET_ASIDE, Status
from taskmanager.engine.stepgraph import Snapshot


@dataclass(frozen=True)
class SpecShape:
    spec: str
    ready_per_level: tuple[int, ...]

    @property
    def depth(self) -> int:
        return len(self.ready_per_level)


@dataclass(frozen=True)
class CrossPlanEdge:
    owner: str
    plan: str
    through: str


def _spec_of(s: Snapshot, node_id: str) -> str | None:
    cursor: str | None = node_id
    while cursor is not None:
        if s.nodes[cursor].kind == NodeKind.SPEC:
            return cursor
        cursor = s.parent(cursor)
    return None


def _plan_of(s: Snapshot, node_id: str) -> str | None:
    cursor = s.parent(node_id)
    while cursor is not None:
        if s.nodes[cursor].kind == NodeKind.PLAN:
            return cursor
        cursor = s.parent(cursor)
    return None


def _open_tasks_under(s: Snapshot, node_id: str) -> list[str]:
    return [
        d
        for d in s.counted_descendants(node_id)
        if s.nodes[d].kind == NodeKind.TASK and s.status(d) != Status.COMPLETED
    ]


def _is_open_task(s: Snapshot, node_id: str) -> bool:
    node = s.nodes[node_id]
    return (
        node.kind == NodeKind.TASK
        and node.status != Status.COMPLETED
        and node.status not in SET_ASIDE
    )


def _waits(s: Snapshot, task: str) -> set[str]:
    """The open tasks `task` waits on. An edge to a task under another plan holds that whole
    plan, which lands as one."""
    plan = _plan_of(s, task)
    waited: set[str] = set()
    for dep in s.inherited_edges(task):
        if dep not in s.nodes:
            continue
        if s.nodes[dep].kind == NodeKind.TASK:
            dep_plan = _plan_of(s, dep)
            if dep_plan is not None and dep_plan != plan:
                waited.update(_open_tasks_under(s, dep_plan))
            elif _is_open_task(s, dep):
                waited.add(dep)
        else:
            waited.update(_open_tasks_under(s, dep))
    waited.discard(task)
    return {w for w in waited if _is_open_task(s, w)}


def spec_shapes(s: Snapshot, touched: list[str]) -> list[SpecShape]:
    @cache
    def level(task: str) -> int:
        return 1 + max((level(w) for w in _waits(s, task)), default=0)

    specs = sorted({sp for n in touched if n in s.nodes and (sp := _spec_of(s, n)) is not None})
    shapes: list[SpecShape] = []
    for spec in specs:
        levels = [level(t) for t in _open_tasks_under(s, spec) if _is_open_task(s, t)]
        if levels:
            shapes.append(
                SpecShape(spec, tuple(levels.count(n) for n in range(1, max(levels) + 1)))
            )
    return shapes


def cross_plan_edges(s: Snapshot, touched: list[str]) -> list[CrossPlanEdge]:
    """Each edge, declared by a node of a touched spec, to a task under a plan other than the
    declaring node's own."""
    specs = {sp for n in touched if n in s.nodes and (sp := _spec_of(s, n)) is not None}
    declared: dict[str, list[str]] = {}
    for source, target in s.edges:
        declared.setdefault(source, []).append(target)
    found: list[CrossPlanEdge] = []
    for spec in sorted(specs):
        for node_id in [spec, *s.descendants(spec)]:
            if s.nodes[node_id].kind == NodeKind.DECISION or s.status(node_id) in SET_ASIDE:
                continue
            own = node_id if s.nodes[node_id].kind == NodeKind.PLAN else _plan_of(s, node_id)
            for dep in declared.get(node_id, ()):
                if dep not in s.nodes or s.nodes[dep].kind != NodeKind.TASK:
                    continue
                dep_plan = _plan_of(s, dep)
                if dep_plan is not None and dep_plan != own and _open_tasks_under(s, dep_plan):
                    found.append(CrossPlanEdge(node_id, dep_plan, dep))
    return found
