import json
from datetime import UTC, datetime
from typing import Any

from taskmanager.core.durations import duration
from taskmanager.core.enums import NodeKind, RelationType, RenderView
from taskmanager.core.models import Job, Node
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import DecisionStatus, FindingState, JobKind, Status
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.decisions.model import answered_decisions_of
from taskmanager.engine.snapshot import display_view, stored_status

_SUBAGENT_LEAD = ("objective", "acceptance", "body", "context")
# `merge` is the landing log: the brief omits it, a fixer reads a landing failure from `tm finding list --open --yaml`.
_SUBAGENT_LOGS = ("reset", "reopen", "deferral", "merge")


def _last_result(record: VerificationRecord | None) -> str:
    if record is None:
        return "not run"
    outcome = "timed out" if record.timed_out else "passed" if record.passed else "failed"
    sha = record.commit_sha[:7] if record.commit_sha else "no commit"
    where = "own branch" if record.on_own_branch else "base"
    took = "" if record.seconds is None else f", {record.seconds:.1f} s"
    return f"{outcome} at {sha}, {where}{took}, by {record.ran_by}"


class MarkdownRenderer:
    def __init__(self, node_repo: NodeRepository, job_repo: JobRepository) -> None:
        self.node_repo = node_repo
        self.job_repo = job_repo

    def render(self, node_id: str, view: RenderView | str = RenderView.FULL) -> str:
        node = self.node_repo.get_node(node_id)
        if not node:
            raise ValueError(f"Node {node_id} not found")

        try:
            v = RenderView(view) if isinstance(view, str) else view
        except ValueError:
            raise ValueError(
                f"Unknown view '{view}'. Supported views: {', '.join(s.value for s in RenderView)}"
            ) from None
        sections = self.node_repo.get_all_sections(node_id)

        if node.kind == NodeKind.DECISION:
            return self._render_decision(node, sections)

        frontmatter_dict: dict[str, Any] = {
            "id": node.id,
            "kind": node.kind.value if hasattr(node.kind, "value") else str(node.kind),
            "title": node.title,
            "status": node.status.value if hasattr(node.status, "value") else str(node.status),
            "priority": node.priority,
        }
        if node.target_repo is not None:
            frontmatter_dict["target_repo"] = node.target_repo
        frontmatter_dict["acceptable_models"] = node.acceptable_models
        frontmatter_dict.update(node.frontmatter)

        yaml_lines = ["---"]
        for k, v_item in frontmatter_dict.items():
            if isinstance(v_item, bool):
                yaml_lines.append(f"{k}: {'true' if v_item else 'false'}")
            elif isinstance(v_item, (list, dict)):
                yaml_lines.append(f"{k}: {json.dumps(v_item)}")
            elif v_item is None:
                yaml_lines.append(f"{k}: null")
            else:
                yaml_lines.append(f"{k}: {v_item}")
        yaml_lines.append("---")
        frontmatter_text = "\n".join(yaml_lines)

        superseded = self._superseded(node)

        if v == RenderView.SUMMARY:
            overview_sec = self.node_repo.get_section(node_id, "overview")
            body = [overview_sec.content] if overview_sec else []
            title = [] if overview_sec else [f"# {node.title}"]
            return "\n\n".join([frontmatter_text, *title, *superseded, *body]) + "\n"

        if v == RenderView.SUBAGENT:
            out = [frontmatter_text]

            parent_ids = self._get_parent_ids(node_id)
            for pid in parent_ids:
                pnode = self.node_repo.get_node(pid)
                if pnode:
                    p_secs = self.node_repo.get_all_sections(pid)
                    for psec in p_secs:
                        if psec.section_key in ("context", "overview"):
                            out.append(f"## Parent Context ({pnode.title})\n\n{psec.content}")

            out.append(f"# Task Brief: {node.title}")
            out.extend(superseded)
            authored = [s for s in sections if s.section_key not in _SUBAGENT_LOGS]
            logs = [
                s for s in sections if s.section_key in _SUBAGENT_LOGS and s.section_key != "merge"
            ]
            lead = [s for k in _SUBAGENT_LEAD for s in authored if s.section_key == k]
            rest = [s for s in authored if s.section_key not in _SUBAGENT_LEAD]
            for sec in [*lead, *rest, *logs]:
                if sec.header:
                    out.append(f"{sec.header}\n\n{sec.content}")
                else:
                    out.append(sec.content)

            out.extend(self._decisions(node_id))
            out.extend(self._report(node_id))

            verifications = self.node_repo.get_verifications(node_id)
            if verifications:
                v_lines = ["### Verifications"]
                results = self.node_repo.last_verification_results([node_id])
                for ver in verifications:
                    pat_str = f" (pattern: {ver.expected_pattern})" if ver.expected_pattern else ""
                    tree_str = " (tree)" if ver.tree else ""
                    count_str = (
                        f" (at least {ver.min_tests} tests, counted by {ver.count_pattern})"
                        if ver.min_tests is not None
                        else ""
                    )
                    v_lines.append(
                        f"- {ver.verification_type.value}: `{ver.target_path}`{pat_str}"
                        f"{tree_str}{count_str} (last: {_last_result(results.get((node_id, ver.row_key)))})"
                    )
                out.append("\n".join(v_lines))

            unfixed = self._children_with_open_findings(node)
            if unfixed:
                out.append(
                    "\n".join(
                        [
                            "### Children with open findings",
                            (
                                "Each landed on this branch with these findings unfixed; they "
                                "are this container's to fix:"
                            ),
                            *unfixed,
                        ]
                    )
                )

            return "\n\n".join(out) + "\n"

        if v == RenderView.FULL:
            out = [frontmatter_text, f"# {node.title}", *superseded]
            for sec in sections:
                if sec.header:
                    out.append(f"{sec.header}\n\n{sec.content}")
                else:
                    out.append(sec.content)
            out.extend(self._report(node_id))
            out.extend(self._landings(node_id))
            return "\n\n".join(out) + "\n"

        raise ValueError(f"Unknown view '{view}'. Supported views: summary, subagent, full")

    def render_recursive(
        self, node_id: str, view: RenderView | str = RenderView.FULL, _seen: set[str] | None = None
    ) -> str:
        """The node's own render, then each child's, depth-first, in `get_children`'s order.

        A spec recurses through its plans into their tasks; a task has no children and returns
        just its own render. `_seen` guards a relation cycle the schema does not otherwise forbid.
        """
        seen = _seen if _seen is not None else set()
        if node_id in seen:
            return f"<!-- {node_id}: already rendered above, relation cycle -->"
        seen.add(node_id)

        parts = [self.render(node_id, view)]
        for child_id in self.node_repo.get_children(node_id):
            parts.append(self.render_recursive(child_id, view, seen))
        return "\n\n---\n\n".join(parts)

    def _report(self, node_id: str) -> list[str]:
        out = self._landing_holds(node_id)
        notes = self.node_repo.get_notes(node_id)
        if notes:
            out.append("\n".join(["### Notes", *(f"- {n.text}" for n in notes)]))
        return out

    def _landings(self, node_id: str) -> list[str]:
        now = datetime.now(tz=UTC)
        lines = [self._landing_line(j, now) for j in self.job_repo.for_node(node_id)]
        lines = [line for line in lines if line]
        return ["\n".join(["### Landings", *lines])] if lines else []

    @staticmethod
    def _landing_line(job: Job, now: datetime) -> str:
        if job.kind != JobKind.MERGE:
            return ""
        started = job.started_at.isoformat() if job.started_at else "—"
        times = (
            ("active", job.active_seconds(now)),
            ("gate", job.gate_seconds()),
            ("lock", job.lock_seconds()),
            ("parked", job.parked_seconds(now)),
        )
        spent = ", ".join(f"{name} {duration(seconds) or '—'}" for name, seconds in times)
        return (
            f"- `{job.id}` {job.repo} → {job.target}, {job.state.value}, started {started}, {spent}"
        )

    def _decisions(self, node_id: str) -> list[str]:
        lines: list[str] = []
        for d in answered_decisions_of(self.node_repo, node_id):
            where = " (merge)" if d["stage"] == "merge" else ""
            lines.append(f"- `{d['id']}`{where}: {d['question']}")
            lines.append(f"  Chosen `{d['option'] or 'custom'}`: {d['label']}")
            lines.extend(f"  > {row}" if row else "  >" for row in d["note"].splitlines())
        return ["\n".join(["### Decisions", *lines])] if lines else []

    def _landing_holds(self, node_id: str) -> list[str]:
        lines = [
            f"- `{d.id}` ({stored_status(d).value}): {d.title}"
            for dep in self.node_repo.landing_dependencies(node_id)
            if (d := self.node_repo.get_node(dep)) is not None
        ]
        return ["\n".join(["### Merge held by", *lines])] if lines else []

    def _superseded(self, node: Node) -> list[str]:
        # Ahead of every section, so a superseded node's old deferral reads as history.
        if node.status != Status.SUPERSEDED:
            return []
        by = display_view(self.node_repo).superseded_by(node.id)
        if not by:
            return []
        return [
            f"Superseded by {by['id']} ({by['status']})"
            if by["status"]
            else f"Superseded by {by['id']}"
        ]

    def _children_with_open_findings(self, node: Any) -> list[str]:
        # Read from each child's findings on every render, never copied into a section. A child
        # with fix off completes with them open, and its parent's review is where they are fixed;
        # one still short of DONE has its own fix round coming.
        lines: list[str] = []
        for child_id in self.node_repo.get_children(node.id):
            child = self.node_repo.get_node(child_id)
            open_ = [
                f.number
                for f in self.node_repo.get_findings(child_id)
                if f.state == FindingState.OPEN
            ]
            if child is not None and child.status == Status.DONE and open_:
                numbers = ", ".join(f"#{n}" for n in open_)
                lines.append(
                    f"- `{child.id}` ({child.title}): {numbers} in `tm finding list {child.id} --open`"
                )
        return lines

    def _render_decision(self, node: Any, sections: list[Any]) -> str:
        data = read_decision(node)
        parts = [f"# Decision: {node.title}", f"Status: {node.status.value}"]
        for sec in sections:
            header = sec.header or f"## {sec.section_key.capitalize()}"
            parts.append(f"{header}\n\n{sec.content}")
        if data.options:
            opt_lines = ["## Options"]
            for opt in data.options:
                mark = " **(recommended)**" if opt.recommended else ""
                desc = f" -- {opt.description}" if opt.description else ""
                opt_lines.append(f"- `{opt.key}`: {opt.label}{mark}{desc}")
            parts.append("\n".join(opt_lines))
        if not data.allow_custom:
            parts.append("## Custom answers\n\nNot allowed; pick one of the options above.")
        landing = set(self.node_repo.landing_blocked(node.id))
        held = [
            f"- `{n}`: its merge" if n in landing else f"- `{n}`"
            for n in self.node_repo.get_blocked_by(node.id)
        ]
        if held:
            parts.append("\n".join(["## Holds", *held]))
        if data.answer is not None:
            answer = data.answer
            lines = ["## Answer", f"Chosen: {answer.option or '(custom)'}"]
            if answer.text:
                lines.append(answer.text)
            if answer.rationale:
                lines.append(f"Rationale: {answer.rationale}")
            lines.append(f"Answered by {answer.answered_by} at {answer.answered_at.isoformat()}")
            parts.append("\n".join(lines))
        elif stored_status(node) == DecisionStatus.WITHDRAWN:
            lines = ["## Withdrawn"]
            if data.withdrawn_reason:
                lines.append(data.withdrawn_reason)
            if data.withdrawn_by and data.withdrawn_at:
                lines.append(f"Withdrawn by {data.withdrawn_by} at {data.withdrawn_at.isoformat()}")
            parts.append("\n\n".join(lines))
        return "\n\n".join(parts) + "\n"

    def _get_parent_ids(self, node_id: str) -> list[str]:
        with self.node_repo.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT source_id FROM node_relations WHERE target_id = ? AND relation_type = ? ORDER BY rowid ASC",
                (node_id, RelationType.CONTAINS.value),
            ).fetchall()
            return [r[0] for r in rows]
