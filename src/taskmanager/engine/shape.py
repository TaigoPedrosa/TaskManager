"""The shape of a spec's open work: how deep its tasks queue behind each other and how many can
run at each depth."""

from dataclasses import dataclass
from functools import cache

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import SET_ASIDE, Status
from taskmanager.engine.chains import meeting
from taskmanager.engine.chains import target as target_of
from taskmanager.engine.snapshot import SnapshotBuilder, lock_index
from taskmanager.engine.stepgraph import Snapshot, start_waits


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


def _tasks_of(s: Snapshot, vertex: str) -> set[str]:
    """The open tasks a step vertex stands for: the task itself, or for a container's landing
    every open task under it."""
    node_id = vertex.removesuffix(".landed")
    if s.nodes[node_id].kind == NodeKind.TASK:
        return {node_id} if _is_open_task(s, node_id) else set()
    return set(_open_tasks_under(s, node_id))


def _levels(s: Snapshot) -> dict[str, int]:
    """Each open task's depth: one past the deepest task it waits on. Two tasks locking one path
    never run together, so the later of them in depth order (then id) waits on the earlier."""
    open_tasks = sorted(t for t in s.nodes if _is_open_task(s, t))
    steps = start_waits(s)
    waits = {
        t: {w for v in steps.get(t, ()) for w in _tasks_of(s, v) if w != t} for t in open_tasks
    }

    @cache
    def base(task: str) -> int:
        return 1 + max((base(w) for w in waits[task]), default=0)

    holders: dict[str, str] = {}
    for task in sorted(open_tasks, key=lambda t: (base(t), t)):
        for key in SnapshotBuilder.lock_set(task, s):
            if key in holders:
                waits[task].add(holders[key])
            holders[key] = task

    @cache
    def level(task: str) -> int:
        return 1 + max((level(w) for w in waits[task]), default=0)

    return {t: level(t) for t in open_tasks}


def spec_shapes(s: Snapshot, touched: list[str]) -> list[SpecShape]:
    depth = _levels(s)
    specs = sorted({sp for n in touched if n in s.nodes and (sp := _spec_of(s, n)) is not None})
    shapes: list[SpecShape] = []
    for spec in specs:
        levels = [depth[t] for t in _open_tasks_under(s, spec) if t in depth]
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


def _container_of(s: Snapshot, task: str, other: str) -> str | None:
    """The node, on `other`'s path up from its task, that sits directly under the lowest ancestor
    the two share, or the other's spec when they share none; None when that ancestor is a plan, whose siblings order themselves."""
    above = {task}
    cursor = s.parent(task)
    while cursor is not None:
        above.add(cursor)
        cursor = s.parent(cursor)
    child, cursor = other, s.parent(other)
    while cursor is not None and cursor not in above:
        child, cursor = cursor, s.parent(cursor)
    if cursor is not None and s.nodes[cursor].kind == NodeKind.PLAN:
        return None
    return child


def file_overlaps(s: Snapshot, touched: list[str]) -> list[str]:
    """One line per open task under a touched spec and per other container whose open tasks
    declare one of its files on the same target: their edits meet where the later landing puts
    the other's code on a branch the task builds on."""
    specs = {sp for n in touched if n in s.nodes and (sp := _spec_of(s, n)) is not None}
    sets, index = lock_index(s)
    lines: list[str] = []
    for task in sorted(t for t in s.nodes if _is_open_task(s, t) and _spec_of(s, t) in specs):
        found: dict[str, tuple[set[str], set[str]]] = {}
        for key in sorted(sets[task]):
            for other in index.get(key, ()):
                if (
                    other == task
                    or not _is_open_task(s, other)
                    or target_of(s, other) != target_of(s, task)
                ):
                    continue
                container = _container_of(s, task, other)
                if container is not None:
                    tasks, files = found.setdefault(container, (set(), set()))
                    tasks.add(other)
                    files.add(key)
        for container, (tasks, files) in sorted(found.items()):
            meets = sorted({meeting(s, task, o) for o in tasks})
            lines.append(
                f"overlap: {task} with {container} ({', '.join(sorted(tasks))}; "
                f"{', '.join(sorted(f.removeprefix(':') for f in files))}): their edits meet when {', '.join(meets)} lands"
            )
    return lines
