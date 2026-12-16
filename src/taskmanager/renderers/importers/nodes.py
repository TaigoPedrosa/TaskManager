from collections.abc import Sequence
from enum import StrEnum
from typing import Any

from pydantic import ValidationError

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import (
    Condition,
    Node,
    NodeSection,
    NodeVerification,
)
from taskmanager.core.status import (
    IN_STEP,
    ConditionStage,
    DecisionStatus,
    Outcome,
    Status,
)
from taskmanager.engine.conditions import is_executable
from taskmanager.engine.config import ProjectConfig
from taskmanager.engine.operations import (
    OperationError,
    child_defaults,
    parse_merge,
)

REFUSED = "import refused, nothing written: "


def _optional[E: StrEnum](kind: type[E], value: Any) -> E | None:
    return None if value is None else kind(value)


class NodeParsing:
    @staticmethod
    def _parse_condition(node_id: str, raw: dict[str, Any]) -> Condition:
        needs = str(raw.get("needs") or "")
        command = str(raw.get("command") or "")
        if not command.strip() or not is_executable(command):
            raise ValueError(
                f"{REFUSED}condition {needs!r} on {node_id!r} has no command that exits 0 once "
                "it holds; a wait nobody can check is a decision"
            )
        return Condition(
            node_id=node_id,
            idx=0,
            needs=needs,
            command=command,
            stage=ConditionStage(raw.get("stage", ConditionStage.CLAIM.value)),
        )

    @staticmethod
    def _parse_status(node_id: str, kind: NodeKind, value: Any) -> Status | DecisionStatus:
        allowed: type[Status | DecisionStatus] = (
            DecisionStatus if kind == NodeKind.DECISION else Status
        )
        try:
            status = allowed(value)
        except ValueError:
            names = ", ".join(s.value for s in allowed)
            raise ValueError(
                f"{REFUSED}node {node_id!r} has status {value!r}, which a {kind.value} cannot "
                f"hold; one of: {names}"
            ) from None
        if status in IN_STEP:
            raise ValueError(
                f"{REFUSED}node {node_id!r} has status {value!r}: a step is entered only by a "
                "claim; import it at the status its step was claimed from"
            )
        return status

    @staticmethod
    def _parse_node(
        data: dict[str, Any],
        default_kind: NodeKind,
        config: ProjectConfig,
        existing: Node | None = None,
        parent: Node | None = None,
        verifications: Sequence[NodeVerification] = (),
        *,
        parentless: bool = False,
        restoring: bool = False,
    ) -> Node:
        """A key the document omits keeps the value the node already has, so importing a document
        again never resets the progress recorded since; a key it states wins. Frontmatter merges
        key by key, a null removing the key; a restore stores it exactly as stated. A new node's flags
        the document leaves out come from `child_defaults`, read against `parent` and the
        `verifications` the document declares."""

        def pick(key: str, default: Any) -> Any:
            if key in data:
                return data[key]
            return getattr(existing, key) if existing is not None else default

        def frontmatter() -> Any:
            if restoring or existing is None or "frontmatter" not in data:
                return pick("frontmatter", {})
            merged = {**existing.frontmatter, **(data["frontmatter"] or {})}
            return {k: v for k, v in merged.items() if v is not None}

        def flag(key: str) -> bool | None:
            value = pick(key, None)
            return None if value is None else bool(value)

        node_id = data["id"]
        kind = NodeKind(data.get("kind", default_kind))
        title = pick("title", None)
        if title is None:
            raise ValueError(
                f"{REFUSED}node {node_id!r} has no title and none exists to fall back to"
            )
        status: Status | DecisionStatus
        if "status" in data:
            status = NodeParsing._parse_status(node_id, kind, data["status"])
        elif existing is not None:
            status = existing.status
        else:
            status = DecisionStatus.OPEN if kind == NodeKind.DECISION else Status.READY
        try:
            node = Node(
                id=node_id,
                kind=kind,
                title=title,
                status=status,
                priority=pick("priority", 50),
                ordinal=pick("ordinal", 0),
                target_repo=pick("target_repo", None),
                acceptable_models=pick("acceptable_models", []),
                frontmatter=frontmatter(),
                requires=list(pick("requires", [])),
                merge_order=list(pick("merge_order", [])),
                branch=pick("branch", None),
                outcome=_optional(Outcome, pick("outcome", None)),
                verdict=pick("verdict", None),
                fix_for=_optional(Outcome, pick("fix_for", None)),
                # A stated status is never a step, so it ends any step the node was in.
                claimed_from=_optional(
                    Status,
                    data.get("claimed_from") if "status" in data else pick("claimed_from", None),
                ),
                review_cycles=int(pick("review_cycles", 0)),
                merge_attempts=int(pick("merge_attempts", 0)),
                step_failures=int(pick("step_failures", 0)),
                # A stated status says where the node is, as a reset does: on its target only
                # at DONE, unless the document states `on_target` beside it.
                on_target=data.get("on_target", False)
                if "status" in data
                else pick("on_target", False),
                investigations=int(pick("investigations", 0)),
                resume_at=_optional(
                    Status,
                    data.get("resume_at") if "status" in data else pick("resume_at", None),
                ),
                # A stated status owes no re-review of a dispute unless the document says so.
                fix_disputed=bool(
                    data.get("fix_disputed", False)
                    if "status" in data
                    else pick("fix_disputed", False)
                ),
                resync=dict(data.get("resync", {}) if "status" in data else pick("resync", {})),
            )
        except ValidationError as exc:
            reasons = "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
            raise ValueError(f"{REFUSED}{reasons}") from None
        try:
            merge = None if (value := pick("merge", None)) is None else parse_merge(value)
        except OperationError as exc:
            raise ValueError(f"{REFUSED}node {node_id!r}: {exc}") from None
        node = child_defaults(
            node,
            parent,
            verifications,
            config=config,
            review=flag("review"),
            fix=flag("fix"),
            merge=merge,
            parentless=parentless,
        )
        if node.fix and not node.review:
            raise ValueError(
                f"{REFUSED}node {node_id!r} sets fix without review: a rejection is fixed by "
                "the node that was reviewed; set review or drop fix"
            )
        return node

    @staticmethod
    def _parse_sections(node_id: str, sections_data: Any) -> list[NodeSection]:
        parsed: list[NodeSection] = []
        if not sections_data:
            return parsed

        if isinstance(sections_data, list):
            for idx, item in enumerate(sections_data, start=1):
                if isinstance(item, NodeSection):
                    parsed.append(item)
                elif isinstance(item, dict):
                    sec_key = str(item.get("section_key") or item.get("key") or f"section_{idx}")
                    header = str(item.get("header") or f"## {sec_key.capitalize()}")
                    content = str(item.get("content", ""))
                    ordinal = int(item.get("ordinal", idx))
                    parsed.append(
                        NodeSection(
                            node_id=node_id,
                            section_key=sec_key,
                            ordinal=ordinal,
                            header=header,
                            content=content,
                        )
                    )
        elif isinstance(sections_data, dict):
            for idx, (key, val) in enumerate(sections_data.items(), start=1):
                if isinstance(val, dict):
                    sec_key = str(val.get("section_key") or val.get("key") or key)
                    header = str(val.get("header") or f"## {sec_key.capitalize()}")
                    content = str(val.get("content", ""))
                    ordinal = int(val.get("ordinal", idx))
                else:
                    sec_key = str(key)
                    header = f"## {sec_key.capitalize()}"
                    content = str(val)
                    ordinal = idx
                parsed.append(
                    NodeSection(
                        node_id=node_id,
                        section_key=sec_key,
                        ordinal=ordinal,
                        header=header,
                        content=content,
                    )
                )

        return parsed
