"""Closing a step: complete, review, release and heartbeat."""

import hashlib
import json
from dataclasses import replace

from taskmanager.core.enums import LedgerCommand, LockType
from taskmanager.core.lockscope import LockKey, Refusal, check_diff, declared_paths
from taskmanager.core.models import Finding, Lease, Node
from taskmanager.core.status import IN_STEP, Event, FindingState, Severity, Status
from taskmanager.db.node_repo import NodeRepository, is_locked_path, locked_key, node_keys
from taskmanager.engine import git as gitops
from taskmanager.engine.claims.core import LIVE_JOBS, Blocker
from taskmanager.engine.claims.findings import _hash_of
from taskmanager.engine.claims.sweep import ClaimsSweep
from taskmanager.engine.conditions import is_executable
from taskmanager.engine.operations import OperationError
from taskmanager.engine.snapshot import writes_migration


def _numbers(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def _scope_refusal(node_id: str, refusal: Refusal) -> str:
    if refusal.parse_error:
        return (
            f"{node_id}'s branch changes {refusal.path}, which does not parse "
            f"({refusal.parse_error}): declare the whole file with "
            f"`tm task declare {node_id} --add {refusal.path}`, or remove the change"
        )
    scope = refusal.key.removeprefix(refusal.path) or "the whole file"
    return (
        f"{node_id}'s branch changes {refusal.path} lines {refusal.first}-{refusal.last} in "
        f"{scope} outside its exclusive keys: declare it with `tm task declare {node_id} --add "
        f"{refusal.key}`, or remove the change"
    )


def _verdict(open_: list[Finding]) -> str:
    """The line shown beside the status, counted from the findings left open."""
    counts = [
        f"{n} {severity.value}"
        for severity in Severity
        if (n := sum(f.severity == severity for f in open_))
    ]
    return ", ".join(counts) + " open" if counts else "nothing open"


def _line(f: Finding) -> str:
    return f"#{f.number} {f.severity.value} {f.at}: {f.breaks}"


def reads_hash(nodes: NodeRepository, node: Node) -> str:
    """What a resumed step reads of `node` beyond its code: its sections, verifications, models,
    edges, conditions and the ids of its siblings. An investigate claim stores it, and its close
    compares it, so a node resumes only after a change its next step reads."""
    read = {
        "sections": [[s.section_key, s.header, s.content] for s in nodes.get_all_sections(node.id)],
        "verifications": sorted(v.row_key for v in nodes.get_verifications(node.id)),
        "models": node.acceptable_models,
        "edges": sorted(nodes.get_dependencies(node.id)),
        "conditions": [[c.needs, c.command, c.stage.value] for c in nodes.get_conditions(node.id)],
        "siblings": sorted(
            {
                child
                for parent in nodes.get_parent_ids(node.id)
                for child in nodes.get_children(parent)
            }
        ),
    }
    return hashlib.sha256(json.dumps(read, sort_keys=True).encode()).hexdigest()


_READ = "its sections, verifications, models, edges, conditions and siblings"


class ClaimsClose(ClaimsSweep):
    def complete(
        self,
        node_id: str,
        agent: str | None = None,
        token: str | None = None,
        superseded_by: list[str] | None = None,
        unchanged: str | None = None,
    ) -> Status:
        node, lease = self._held(
            node_id, (Status.IMPLEMENTING, Status.FIXING, Status.INVESTIGATING), agent, token
        )
        if node.status == Status.INVESTIGATING:
            return self._end_investigation(
                node, lease, agent, token, superseded_by or [], unchanged
            )
        if superseded_by:
            raise OperationError("--superseded-by closes an investigation only", 400)
        if unchanged is not None:
            raise OperationError("--unchanged closes an investigation only", 400)
        findings = self.nodes.get_findings(node_id)
        unanswered = [f.number for f in findings if f.state == FindingState.OPEN]
        if unanswered:
            raise OperationError(
                f"{node_id} has unanswered findings {_numbers(unanswered)}: answer each with "
                f"`tm finding close` or `tm finding dispute` first",
                409,
            )
        written = self._with_written_migrations(node)
        if node.status == Status.IMPLEMENTING:
            self._require_commit(node)
        self._require_green_tip(node)
        if node.status == Status.FIXING:
            disputed = self._disputed_since_verdict(node_id, findings)
            written = written.model_copy(update={"fix_disputed": disputed})
        status = self._advance(
            written, Event.COMPLETE, "task complete", holding=(lease, agent, token)
        )
        if (written.review, written.fix) != (node.review, node.fix):
            self._ledger(LedgerCommand.TASK_UPDATE.value, node_id, {"review": True, "fix": True})
        return status

    def _require_commit(self, node: Node) -> None:
        """An implement closes with work on its own branch: a commit made anywhere else, the
        project's checkout included, never reaches the landing."""
        repo = node.target_repo or "."
        branch = self.branch_of(node.id)
        repo_dir = self.root / repo
        if gitops.rev_list(repo_dir, f"{self._step_diff_base(node, repo)}..{branch}"):
            return
        tip = gitops.rev_parse(repo_dir, branch)
        raise OperationError(
            f"{node.id}'s branch {branch} (tip {tip[:12] or 'missing'}) carries no commit its "
            "target lacks: commit the work on that branch inside the claim's worktree, never in "
            "the project's checkout",
            409,
        )

    def _require_green_tip(self, node: Node) -> None:
        """Every row the landing runs has a passing stored result at the branch tip's sha."""
        rows, repo_for = self.verification_rows(node.id)
        if not rows:
            return
        branch = self.branch_of(node.id)
        tips = {
            repo: gitops.rev_parse(self.root / (repo or "."), branch)
            for repo in set(repo_for.values())
        }
        last = self.nodes.last_verification_results({v.node_id for v in rows})
        stale = []
        for v in rows:
            record = last.get((v.node_id, v.row_key))
            tip = tips[repo_for[v.node_id]]
            if record is None or not tip or record.commit_sha != tip or not record.passed:
                stale.append(f"{v.node_id} #{v.id} {v.verification_type.value} {v.target_path}")
        if stale:
            raise OperationError(
                f"{node.id}'s landing runs rows with no passing result at the branch tip: "
                f"{'; '.join(stale)}. Run `tm verify run {node.id} --ref {branch}` and fix "
                "what fails",
                409,
            )

    def answered_since_verdict(self, node_id: str) -> list[int] | None:
        """The findings closed or disputed after the node's last verdict and neither opened again
        nor ruled since, for a review claimed from FIXED; None for any other claim. A ruled
        finding is the owner's, and the claim lists it under `ruled`."""
        node = self.node(node_id)
        if node.status != Status.REVIEWING or node.claimed_from != Status.FIXED:
            return None
        answered: set[int] = set()
        for event in self.ops.ledger_repo.events_of([node_id]).get(node_id, []):
            if event.command == "task review":
                answered.clear()
            elif event.command in ("finding closed", "finding disputed"):
                answered.add(int(event.payload["number"]))
            elif event.command in ("finding open", "finding ruled"):
                answered.discard(int(event.payload["number"]))
        return sorted(answered)

    def _disputed_since_verdict(self, node_id: str, findings: list[Finding]) -> bool:
        """A blocking finding disputed since the node's last verdict: no review has read the
        dispute, so the fix lands only once one has, whatever the node's sensitivity."""
        disputed: set[int] = set()
        for event in self.ops.ledger_repo.events_of([node_id]).get(node_id, []):
            if event.command == "task review":
                disputed.clear()
            elif event.command == "finding disputed":
                disputed.add(int(event.payload["number"]))
        return any(
            f.number in disputed
            and f.state == FindingState.DISPUTED
            and f.severity == Severity.BLOCKING
            for f in findings
        )

    def _end_investigation(
        self,
        node: Node,
        lease: Lease,
        agent: str | None,
        token: str | None,
        superseded_by: list[str],
        unchanged: str | None = None,
    ) -> Status:
        if unchanged is not None:
            return self._hand_back_unchanged(node, lease, agent, token, superseded_by, unchanged)
        # A split replaces the node, so nothing resumes to read what it would have changed.
        if not superseded_by and reads_hash(self.nodes, node) == lease.investigate_hash:
            raise OperationError(
                f"nothing {node.id}'s resumed step reads changed since the claim ({_READ}), so "
                "it would fail the same way: change what made it fail, or close with "
                '--unchanged "<cause>", which hands the node to its owner',
                409,
            )
        # The findings are the step it returns to; the investigation neither answers them nor
        # writes code, so no migration scan runs.
        with self.nodes.transaction():
            status = self._advance(
                node, Event.COMPLETE, "task complete", holding=(lease, agent, token)
            )
            # The lease is gone by now: `validation._busy` refuses a status change under one.
            for new_id in superseded_by:
                self.ops.supersede(node.id, new_id)
        return Status.SUPERSEDED if superseded_by else status

    def _hand_back_unchanged(
        self,
        node: Node,
        lease: Lease,
        agent: str | None,
        token: str | None,
        superseded_by: list[str],
        cause: str,
    ) -> Status:
        """The investigation is spent with nothing changed, and the failed decision carries the
        cause to the owner."""
        if superseded_by:
            raise OperationError(
                "--unchanged hands the node to its owner and --superseded-by replaces it: pass one",
                400,
            )
        if not cause.strip():
            raise OperationError("--unchanged names the cause no change of yours reaches", 400)
        held = lease.investigate_hash
        if held is not None and reads_hash(self.nodes, node) != held:
            raise OperationError(
                f"--unchanged says nothing changed, but what {node.id}'s resumed step reads "
                f"({_READ}) changed since the claim: drop --unchanged, or hand the node back "
                "with `tm task release --blocked --decision`",
                409,
            )
        return self._advance(
            node,
            Event.RELEASE,
            "task complete",
            reason=f"its investigation changed nothing its step reads: {cause.strip()}",
            holding=(lease, agent, token),
        )

    def _step_diff_base(self, node: Node, repo: str) -> str:
        base = self.target_ref(node.id, repo)
        if not gitops.rev_parse(self.root / repo, base):
            base = self.ops.top_ref(repo, self.ops.default_branch(repo))
        return base

    def _with_written_migrations(self, node: Node) -> Node:
        """`node` declaring each file under its repository's `migrations` its branch changes: a
        step that writes a migration makes the node a migration writer from then on, so it is
        reviewed and fixed, its fix is re-reviewed and it holds its repository's migration chain. Any other changed file the
        node does not declare, bar the repository's `unlocked_files`, refuses the close: no claim
        locked it, so another node may be writing it. A line the node's keys and modes do not
        allow refuses it too, for a container's fix against its descendants' keys and its own."""
        repo = node.target_repo
        if self.is_container(node) or repo is None:
            locked = self.snapshots.checked_set(node.id, self.snapshots.build())
            for member in self.repos_of(node.id):
                prefix = locked_key(member, "")
                self._require_scope(
                    node,
                    member,
                    [
                        LockKey(replace(k.key, path=k.key.path.removeprefix(prefix)), k.mode)
                        for k in locked
                        if k.key.path.startswith(prefix)
                    ],
                )
            return node
        repo_dir = self.root / repo
        base = self._step_diff_base(node, repo)
        keys = node_keys(node, self.nodes.get_verifications(node.id))
        declared = declared_paths(keys)
        repo_config = self.config.repo(repo)
        written = []
        undeclared = []
        for f in gitops.changed_files(repo_dir, base, self.branch_of(node.id)):
            if f in declared:
                continue
            if writes_migration([f], repo_config.migrations):
                written.append(f)
            elif is_locked_path(f, repo_config.unlocked_files):
                undeclared.append(f)
        if undeclared:
            raise OperationError(
                f"{node.id}'s branch changes {', '.join(undeclared)}, which declared_files does "
                "not list: remove each from the branch, or declare it with "
                f"`tm task update {node.id} --set declared_files=[...]`",
                409,
            )
        self._require_scope(node, repo, keys)
        if not written:
            return node
        listed = list(node.frontmatter.get("declared_files") or [])
        frontmatter = {**node.frontmatter, "declared_files": [*listed, *written]}
        return node.model_copy(update={"frontmatter": frontmatter, "review": True, "fix": True})

    def _require_scope(self, node: Node, repo: str, held: list[LockKey]) -> None:
        """Refuses the close when `node`'s branch changes a line of `repo` that `held`, its keys
        there, do not allow. A file a whole-file exclusive key covers is never read."""
        whole = {k.key.path for k in held if k.mode == LockType.EXCLUSIVE and k.key.kind == "file"}
        paths = {k.key.path for k in held} - whole
        branch = self.branch_of(node.id)
        repo_dir = self.root / repo
        if not paths or not gitops.rev_parse(repo_dir, branch):
            return
        base = self._step_diff_base(node, repo)
        origin = gitops.merge_base(repo_dir, base, branch)
        refusals = check_diff(
            held,
            gitops.unified_diff(repo_dir, base, branch),
            {path: gitops.show(repo_dir, origin, path) for path in paths},
            {path: gitops.show(repo_dir, branch, path) for path in paths},
        )
        if refusals:
            raise OperationError(_scope_refusal(node.id, refusals[0]), 409)

    def review(
        self,
        node_id: str,
        approve: bool | None,
        clean: bool = False,
        agent: str | None = None,
        token: str | None = None,
    ) -> Status:
        node, lease = self._held(node_id, (Status.REVIEWING,), agent, token)
        findings = self.nodes.get_findings(node_id)
        recorded = _hash_of(findings) != lease.review_hash
        if clean and recorded:
            raise OperationError(
                f"--clean says nothing was found, but {node_id}'s findings changed since the "
                "claim: drop --clean",
                409,
            )
        if not clean and not recorded:
            raise OperationError(
                f"no finding on {node_id} was recorded or reopened since the claim: record each "
                "with `tm finding add`, or pass --clean when nothing is found",
                409,
            )
        open_ = [f for f in findings if f.state == FindingState.OPEN]
        blocking = [f.number for f in open_ if f.severity == Severity.BLOCKING]
        if approve is None:
            approve = not blocking
        if approve and blocking:
            raise OperationError(
                f"{node_id} has open blocking findings {_numbers(blocking)}: reject it, since "
                "a blocking finding holds the landing",
                409,
            )
        if not approve and not blocking:
            raise OperationError(
                f"{node_id} has no open blocking finding: approve it, since minor findings are "
                "fixed after it lands",
                409,
            )
        event = Event.APPROVE if approve else Event.REJECT
        return self._advance(
            node,
            event,
            "task review",
            verdict=_verdict(open_),
            evidence="\n".join(_line(f) for f in open_),
            holding=(lease, agent, token),
        )

    def release(
        self,
        node_id: str,
        blocked: Blocker | None = None,
        agent: str | None = None,
        token: str | None = None,
    ) -> Status:
        node = self.node(node_id)
        lease = self.runtime.get_lease(node_id)
        if lease is None:
            raise OperationError(f"{node_id} holds no lease to release", 409)
        self.own(node_id, lease, agent, token)
        if blocked is not None:
            if not (blocked.depends or blocked.decision or blocked.condition):
                raise OperationError(
                    "--blocked names what the node now waits on: --depends, --decision or "
                    "--condition",
                    400,
                )
            if blocked.condition is not None and not is_executable(blocked.condition.command):
                raise OperationError(
                    "a condition needs a command that exits 0 once it holds; a question for a "
                    "person is a --decision",
                    400,
                )
            self._check_edges(node_id, blocked.depends)
        has_job = any(j.state in LIVE_JOBS for j in self.jobs.for_node(node_id))
        if Status(node.status) not in IN_STEP and not has_job:
            raise OperationError(f"{node_id} is {node.status}, not mid-step", 409)
        event = Event.RELEASE_BLOCKED if blocked is not None else Event.RELEASE
        with self.nodes.transaction():
            # The job rows roll back with a refused release; the process stops only on commit.
            self._expire_jobs(node_id)
            return self._advance(node, event, "task release", blocker=blocked)

    def heartbeat(self, node_id: str) -> bool:
        return self.runtime.heartbeat(node_id)
