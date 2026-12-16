from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast

from taskmanager.core.enums import (
    LedgerCommand,
    NodeKind,
    RelationType,
)
from taskmanager.core.failed_decision import failed_question
from taskmanager.core.models import (
    Node,
    NodeRelation,
    NodeSection,
)
from taskmanager.core.status import (
    ConditionStage,
    DecisionEffect,
    DecisionStatus,
    Ruling,
)
from taskmanager.db.schema import OWED_ACTOR, OWED_RE, as_current_failed_decision
from taskmanager.engine.decisions import (
    DecisionAnswer,
    DecisionData,
    DecisionOption,
    apply_effect,
    chosen_effect,
    read_decision,
    write_decision,
)
from taskmanager.engine.decisions.effects import apply_ruling, lift_ruling
from taskmanager.engine.decisions.model import finding_ref
from taskmanager.engine.operations.core import (
    OperationError,
    OperationsCore,
    check_slug,
)
from taskmanager.engine.snapshot import (
    stored_status,
)

if TYPE_CHECKING:
    from taskmanager.engine.operations import Operations

# What each owed step's decision asks: the debt as its question names it, the way to pay it, and
# the option that does.
_OWED: Final = {
    "review": (
        "its review still owed",
        "review it",
        "review|Review it|{reopen}a review task whose verification reads those commits|none",
    ),
    "fix": (
        "the fix of its minor findings still owed",
        "fix them",
        "fix|Fix them|{reopen}a fix task for its open minor findings|none",
    ),
}


def _owed_question(node_id: str, owed: str, was: str, squashes: Mapping[str, str]) -> str:
    commits = (
        f"its squash commits are {', '.join(f'{repo} {sha}' for repo, sha in squashes.items())}"
        if squashes
        else "its :merge records no squash commit"
    )
    debt, pay, _ = _OWED[owed]
    return (
        f"{node_id} is merged with {debt} (migrated from {was}); {commits}. "
        f"Accept it as merged, or {pay}?"
    )


class DecisionWrites(OperationsCore):
    @staticmethod
    def _parse_option(raw: str | DecisionOption) -> DecisionOption:
        if isinstance(raw, DecisionOption):
            return raw.model_copy()
        parts = raw.split("|")
        key = parts[0].strip() if parts else ""
        label = parts[1].strip() if len(parts) > 1 else ""
        if not key or not label or len(parts) > 5:
            raise OperationError(
                f"--option takes 'key|Label|description|effect|ruling', got '{raw}'", 400
            )
        description = parts[2].strip() if len(parts) > 2 else ""
        named = (parts[3].strip() if len(parts) > 3 else "") or DecisionEffect.NONE.value
        try:
            effect = DecisionEffect(named)
        except ValueError as exc:
            raise OperationError(
                f"'{named}' is not an effect (effects: {', '.join(DecisionEffect)})", 400
            ) from exc
        ruled = parts[4].strip() if len(parts) > 4 else ""
        try:
            ruling = Ruling(ruled) if ruled else None
        except ValueError as exc:
            raise OperationError(
                f"'{ruled}' is not a ruling (rulings: {', '.join(Ruling)})", 400
            ) from exc
        return DecisionOption(
            key=key, label=label, description=description, effect=effect, ruling=ruling
        )

    def _named_findings(self, refs: list[str], options: list[DecisionOption]) -> list[str]:
        """Each finding `refs` names, as `<node>#<number>`, once: it exists and no other
        decision ruled it, and some option rules on it, as only `refs` give a ruling a finding."""
        ruling = any(o.ruling is not None for o in options)
        if ruling and not refs:
            raise OperationError("an option's ruling needs --findings naming what it rules on", 400)
        if refs and not ruling:
            raise OperationError(
                "--findings names what an option's ruling rules on: give an option one, as "
                f"its fifth field ({', '.join(Ruling)})",
                400,
            )
        named: list[str] = []
        for ref in refs:
            try:
                node_id, number = finding_ref(ref)
            except ValueError as exc:
                raise OperationError(str(exc), 400) from exc
            found = next(
                (f for f in self.node_repo.get_findings(node_id) if f.number == number), None
            )
            if found is None:
                raise OperationError(f"{node_id} has no finding {number}", 404)
            if found.ruled_by is not None:
                raise OperationError(
                    f"{node_id}#{number} is already ruled {found.ruling} by {found.ruled_by}: a "
                    "finding is ruled once, so reopen that decision to rule it again",
                    409,
                )
            if (canonical := f"{node_id}#{number}") not in named:
                named.append(canonical)
        return named

    def _refuse_unlinkable(self, node_id: str) -> None:
        node = self.node_repo.get_node(node_id)
        if node is None:
            raise OperationError(f"node '{node_id}' not found", 404)
        if node.kind == NodeKind.DECISION:
            raise OperationError(f"'{node_id}' is a decision; a decision waits on nothing", 400)

    def _get_decision(self, decision_id: str) -> Node:
        node = self.node_repo.get_node(decision_id)
        if node is None or node.kind != NodeKind.DECISION:
            raise OperationError(f"decision '{decision_id}' not found", 404)
        return node

    def add_decision(
        self,
        question: str,
        slug: str | None = None,
        priority: int = 50,
        context: str | None = None,
        options: list[str] | list[DecisionOption] | None = None,
        recommend: str | None = None,
        allow_custom: bool = True,
        raised_by: str | None = None,
        blocks: list[str] | None = None,
        subject: str | None = None,
        custom_effect: DecisionEffect = DecisionEffect.NONE,
        blocks_merge: list[str] | None = None,
        findings: list[str] | None = None,
    ) -> str:
        if slug:
            check_slug(slug)
        parsed_options = [self._parse_option(o) for o in options or []]
        named = self._named_findings(findings or [], parsed_options)
        keys = [o.key for o in parsed_options]
        if len(keys) != len(set(keys)):
            raise OperationError("option keys must be unique", 400)
        if recommend is not None and recommend not in keys:
            raise OperationError(f"'{recommend}' is not one of the option keys", 400)
        for opt in parsed_options:
            opt.recommended = opt.key == recommend

        stages = {task_id: ConditionStage.CLAIM for task_id in blocks or []}
        twice = sorted(set(stages) & set(blocks_merge or []))
        if twice:
            raise OperationError(
                f"{', '.join(twice)} named in both --blocks and --blocks-merge: name each once",
                400,
            )
        stages.update({task_id: ConditionStage.MERGE for task_id in blocks_merge or []})
        for task_id in stages:
            self._refuse_unlinkable(task_id)
        if subject is not None and self.node_repo.get_node(subject) is None:
            raise OperationError(f"'{subject}' not found", 404)

        data = DecisionData(
            options=parsed_options,
            allow_custom=allow_custom,
            raised_by=raised_by,
            subject=subject,
            custom_effect=custom_effect,
            findings=named,
        )
        with self.node_repo.transaction():
            decision_id = self._new_id(f"decision-{slug}" if slug else None, "decision-D")
            node = Node(
                id=decision_id,
                kind=NodeKind.DECISION,
                title=question,
                status=DecisionStatus.OPEN,
                priority=priority,
                frontmatter={"decision": data.model_dump(mode="json")},
            )
            self.node_repo.save_node(node)
            if context:
                self.node_repo.save_section(
                    NodeSection(
                        node_id=decision_id,
                        section_key="context",
                        ordinal=1,
                        header="## Context",
                        content=context,
                    )
                )
            for task_id, stage in stages.items():
                self.node_repo.add_relation(
                    NodeRelation(
                        source_id=task_id,
                        target_id=decision_id,
                        relation_type=RelationType.DEPENDS_ON,
                        stage=stage,
                    )
                )
        self._ledger(
            LedgerCommand.DECISION_ADD,
            target_id=decision_id,
            payload={"question": question, **({"findings": named} if named else {})},
        )
        return decision_id

    def raise_owed_reviews(self, squashes: Callable[[str], Mapping[str, str]]) -> list[str]:
        """One decision for each node whose `:merge` holds an owed review or fix and that has none
        yet, keyed by the node's id, so a run that stopped partway raises only the ones it
        missed. `squashes` reads a node's squash commits. Each is about its node and blocks
        nothing. Returns the ids it raised."""
        raised = []
        for node in self.node_repo.list_nodes():
            merge = self.node_repo.get_section(node.id, "merge")
            if merge is None or (found := OWED_RE.search(merge.content)) is None:
                continue
            if self.node_repo.get_node(f"decision-owed-review-{node.id}") is not None:
                continue
            owed, was = found.group(1), found.group(2)
            reopen = f"tm task reopen {node.id}, then tm task add "
            raised.append(
                self.add_decision(
                    _owed_question(node.id, owed, was, squashes(node.id)),
                    slug=f"owed-review-{node.id}",
                    options=[
                        "accept|Accept as merged|nothing changes|none",
                        _OWED[owed][2].format(reopen=reopen),
                    ],
                    raised_by=OWED_ACTOR,
                    subject=node.id,
                )
            )
        return raised

    def answer_decision(
        self,
        decision_id: str,
        option: str | None = None,
        text: str = "",
        rationale: str = "",
        by: str = "cli",
    ) -> None:
        # The status check and the write share one transaction: two answers cannot both find
        # the decision open.
        with self.node_repo.transaction():
            node = self._get_decision(decision_id)
            if stored_status(node) != DecisionStatus.OPEN:
                raise OperationError(f"decision '{decision_id}' is not open; reopen it first", 409)
            data = read_decision(node)
            if option is not None:
                if option not in {o.key for o in data.options}:
                    raise OperationError(f"'{option}' is not an option of '{decision_id}'", 400)
            elif not data.allow_custom:
                raise OperationError(
                    f"decision '{decision_id}' does not allow a custom answer", 400
                )
            elif not text:
                raise OperationError("give --option or --custom", 400)

            data.answer = DecisionAnswer(
                option=option,
                text=text,
                rationale=rationale,
                answered_by=by,
                answered_at=datetime.now(tz=UTC),
            )
            write_decision(node, data)
            node.status = DecisionStatus.ANSWERED
            node.updated_at = datetime.now(tz=UTC)
            effect = chosen_effect(data)
            self.node_repo.save_node(node)
            ruled = apply_ruling(cast("Operations", self), decision_id, data, option)
            affected = apply_effect(cast("Operations", self), decision_id, effect)
        self._ledger(
            LedgerCommand.DECISION_ANSWER,
            target_id=decision_id,
            payload={"option": option, "effect": effect.value, "affected": affected},
            diff={"answer": {"text": text, "rationale": rationale, "by": by}},
        )
        for finding in ruled:
            self._ledger(
                "finding ruled",
                target_id=finding.node_id,
                payload={
                    "number": finding.number,
                    "ruling": finding.ruling,
                    "decision": decision_id,
                },
            )

    def reopen_decision(self, decision_id: str) -> None:
        with self.node_repo.transaction():
            node = self._get_decision(decision_id)
            if stored_status(node) == DecisionStatus.OPEN:
                raise OperationError(f"decision '{decision_id}' is already open", 409)
            data = read_decision(node)
            lifted = lift_ruling(cast("Operations", self), decision_id, data)
            data.answer = None
            data.withdrawn_reason = ""
            data.withdrawn_by = None
            data.withdrawn_at = None
            write_decision(node, data)
            if as_current_failed_decision(node.frontmatter):
                node.title = failed_question(node.frontmatter["decision"]["subject"])
            node.status = DecisionStatus.OPEN
            node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(node)
        self._ledger(LedgerCommand.DECISION_REOPEN, target_id=decision_id)
        for finding in lifted:
            self._ledger(
                "finding ruled",
                target_id=finding.node_id,
                payload={"number": finding.number, "ruling": None, "decision": decision_id},
            )

    def withdraw_decision(self, decision_id: str, reason: str = "") -> None:
        with self.node_repo.transaction():
            node = self._get_decision(decision_id)
            if stored_status(node) != DecisionStatus.OPEN:
                raise OperationError(f"decision '{decision_id}' is not open", 409)
            data = read_decision(node)
            data.withdrawn_reason = reason
            data.withdrawn_by = self.actor
            data.withdrawn_at = datetime.now(tz=UTC)
            write_decision(node, data)
            node.status = DecisionStatus.WITHDRAWN
            node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(node)
        self._ledger(
            LedgerCommand.DECISION_WITHDRAW, target_id=decision_id, payload={"reason": reason}
        )

    def link_decision(
        self,
        decision_id: str,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        stage: ConditionStage = ConditionStage.CLAIM,
    ) -> None:
        """Each of `add` waits on the decision at `stage`, an edge already there taking it; each
        of `remove` stops waiting. A node mid-step takes the edge too: its step ends as it would
        have, and the edge holds the next one."""
        self._get_decision(decision_id)
        add_ids = add or []
        remove_ids = remove or []
        for task_id in add_ids:
            self._refuse_unlinkable(task_id)
        for task_id in remove_ids:
            if decision_id not in self.node_repo.get_dependencies(task_id):
                raise OperationError(f"'{task_id}' does not wait on '{decision_id}'", 409)
        with self.node_repo.transaction():
            for task_id in add_ids:
                self.node_repo.add_relation(
                    NodeRelation(
                        source_id=task_id,
                        target_id=decision_id,
                        relation_type=RelationType.DEPENDS_ON,
                        stage=stage,
                    )
                )
            for task_id in remove_ids:
                self.node_repo.remove_relation(task_id, decision_id, RelationType.DEPENDS_ON)
        self._ledger(
            LedgerCommand.DECISION_LINK,
            target_id=decision_id,
            payload={"add": add_ids, "remove": remove_ids, "stage": stage.value},
        )
