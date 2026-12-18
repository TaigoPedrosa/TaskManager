import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime

from taskmanager.core.enums import (
    CONTAINERS,
    LedgerCommand,
    NodeKind,
    VerificationType,
)
from taskmanager.core.lockscope import LockKeyError, declared_keys
from taskmanager.core.models import (
    NodeVerification,
)
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.engine import git as gitops
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations.core import (
    OperationError,
    OperationsCore,
    VerifiedSet,
)
from taskmanager.engine.verification import (
    VerificationResult,
    codegraph_flags,
)


def merged_options(
    stored: NodeVerification, verification_type: VerificationType, given: str | None
) -> str | None:
    """The `codegraph_query_json` of a replaced row: a row of the same type keeps the options the
    call does not give, a test_command key by key; a row of another type keeps only the given."""
    if verification_type != stored.verification_type:
        return given
    if given is None:
        return stored.codegraph_query_json
    if verification_type != VerificationType.TEST_COMMAND or stored.codegraph_query_json is None:
        return given
    return json.dumps({**json.loads(stored.codegraph_query_json), **json.loads(given)})


class VerificationWrites(OperationsCore):
    @staticmethod
    def _refuse_unlockable(ver: NodeVerification) -> None:
        """A path the lock grammar refuses (absolute, `..`) is refused here, before it is stored,
        so no claim of the node has to."""
        try:
            declared_keys({}, [ver])
        except LockKeyError as exc:
            raise OperationError(f"{ver.node_id}: {exc}", 400) from None

    def add_verification(
        self,
        task_id: str,
        verification_type: VerificationType,
        target: str,
        pattern: str | None = None,
        query_json: str | None = None,
        token: str | None = None,
    ) -> NodeVerification:
        if self.node_repo.get_node(task_id) is None:
            raise OperationError(f"task '{task_id}' not found", 404)
        self.refuse_leased_brief(task_id, token)
        try:
            codegraph_flags(query_json)
        except ValueError as e:
            raise OperationError(f"{task_id}: codegraph_query {target!r} {e}", 400) from None
        ver = NodeVerification(
            node_id=task_id,
            verification_type=verification_type,
            target_path=target,
            expected_pattern=pattern,
            codegraph_query_json=query_json,
        )
        self._refuse_unlockable(ver)
        with self._checked({task_id}):
            self.node_repo.add_verification(ver)
            if ver.id is None:
                stored = next(
                    v
                    for v in self.node_repo.get_verifications(task_id)
                    if (v.verification_type, v.target_path, v.expected_pattern or "")
                    == (verification_type, target, pattern or "")
                )
                raise OperationError(
                    f"{task_id} already holds this {verification_type.value} verification "
                    f"(id {stored.id}); nothing added",
                    409,
                )
            self._ledger(
                LedgerCommand.VERIFICATION_ADD,
                target_id=task_id,
                payload={"type": verification_type.value, "target": target},
            )
        return ver

    def remove_verification(
        self, task_id: str, verification_id: int, token: str | None = None
    ) -> None:
        self.refuse_leased_brief(task_id, token)
        if not self.node_repo.remove_verification(task_id, verification_id):
            raise OperationError(f"Task '{task_id}' has no verification {verification_id}", 404)
        self._ledger(
            "verify remove", target_id=task_id, payload={"verification_id": verification_id}
        )

    def replace_verification(
        self,
        task_id: str,
        verification_id: int,
        verification_type: VerificationType,
        target: str,
        pattern: str | None,
        finding: int,
        options: str | None = None,
    ) -> NodeVerification:
        """Rewrites one row in place, keeping its id, for the finding it answers. A row of the
        same type keeps the options the call does not give; another type keeps only its own."""
        stored = next(
            (v for v in self.node_repo.get_verifications(task_id) if v.id == verification_id),
            None,
        )
        if stored is None:
            raise OperationError(f"Task '{task_id}' has no verification {verification_id}", 404)
        try:
            codegraph_flags(options)
        except ValueError as e:
            raise OperationError(f"{task_id}: codegraph_query {target!r} {e}", 400) from None
        if not any(f.number == finding for f in self.node_repo.get_findings(task_id)):
            raise OperationError(f"{task_id} has no finding #{finding}", 404)
        ver = NodeVerification(
            id=verification_id,
            node_id=task_id,
            verification_type=verification_type,
            target_path=target,
            expected_pattern=pattern,
            codegraph_query_json=merged_options(stored, verification_type, options),
        )
        self._refuse_unlockable(ver)
        with self._checked({task_id}):
            self.node_repo.add_verification(ver)
            self._ledger(
                "verify replace",
                target_id=task_id,
                payload={
                    "verification_id": verification_id,
                    "finding": finding,
                    "type": verification_type.value,
                    "target": target,
                },
            )
        return ver

    def run_verifications(
        self, task_id: str | None, ref: str | None = None
    ) -> tuple[bool, list[VerificationResult]]:
        sets = self.verify_sets(task_id, ref)
        return all(s.passed for s in sets), [r for s in sets for r in s.results]

    def verification_set(
        self, node_id: str
    ) -> tuple[list[NodeVerification], dict[str, str | None]]:
        """The rows a run or a landing of `node_id` checks and the repository each row's node
        targets, by node id. A container's set is its own rows, read in the first repository it
        lands in, then each counted descendant task whose landing chain passes through it, or
        every one when the container lands on the top branch."""
        node = self.node_repo.get_node(node_id)
        if node is None:
            raise OperationError(f"task '{node_id}' not found", 404)
        if node.kind not in CONTAINERS:
            return self.node_repo.get_verifications(node_id), {node_id: node.target_repo}
        ids = [node_id]
        repo_for: dict[str, str | None] = {
            node_id: next(iter(self.repos_of(node_id)), None) or node.target_repo
        }
        at_top = self.landing_parent(node_id) is None
        for d in self.counted_descendants(node_id):
            child = self.node_repo.get_node(d)
            if child is not None and child.kind == NodeKind.TASK:
                if not at_top:
                    step = self.landing_parent(d)
                    while step is not None and step != node_id:
                        step = self.landing_parent(step)
                    if step is None:
                        continue
                ids.append(d)
                repo_for[d] = child.target_repo
        return [v for i in ids for v in self.node_repo.get_verifications(i)], repo_for

    def verify_sets(self, task_id: str | None, ref: str | None = None) -> list[VerifiedSet]:
        """Each task's rows run as one set under its own `verify_budget`, in task order; a
        container's whole set runs under one, its results split per node. A set's seconds are
        the wall time of the run that produced it, so a cached or shared row adds none."""
        if ref is not None and not task_id:
            raise OperationError("--ref checks one task's repo; pass a task id", 400)

        repo_for_node: dict[str, str | None] = {}
        if task_id:
            vers, repo_for_node = self.verification_set(task_id)
        else:
            vers = []
            for t in self.node_repo.list_nodes(kind=NodeKind.TASK):
                repo_for_node[t.id] = t.target_repo
                vers.extend(self.node_repo.get_verifications(t.id))

        if not vers:
            raise OperationError(
                "No verifications to run: an empty check set proves nothing. Add one with "
                "`tm verify add`.",
                400,
            )

        # With no ref asked for, each task is read on its own branch until it lands, then where
        # its chain lands at the top.
        by_node: dict[str, list[NodeVerification]] = {}
        for v in vers:
            by_node.setdefault(v.node_id, []).append(v)
        branches = {n: self.landing_branch(n, repo_for_node[n]) for n in by_node}
        refs = {
            n: ref if ref is not None else self._own_branch_ref(n, branches[n]) for n in by_node
        }
        config = ConfigStore(self._project_root()).project()
        engine = self.verification_engine
        head = self.node_repo.get_node(task_id) if task_id else None
        container = head is not None and head.kind in CONTAINERS
        groups = [list(by_node)] if container else [[n] for n in by_node]
        sets: list[VerifiedSet] = []
        wall = 0.0
        for group in groups:
            rows = [v for n in group for v in by_node[n]]
            began = engine.clock.monotonic()
            results = engine.verify_all(
                rows,
                repo_for_node,
                branch_for_node=branches,
                timeout=config.verify_timeout,
                jobs=config.verify_jobs,
                budget=config.verify_budget,
                ref_for_node=refs,
            )
            elapsed = engine.clock.monotonic() - began
            wall += elapsed
            why = {
                n: self._unread(n, repo_for_node[n], branches[n])
                for n in group
                if refs[n] is None
                and not all(r.passed for v, r in zip(rows, results, strict=True) if v.node_id == n)
            }
            results = [
                replace(r, message=f"{r.message}; {why[v.node_id]}")
                if not r.passed and why.get(v.node_id)
                else r
                for v, r in zip(rows, results, strict=True)
            ]
            self.record_results(rows, results)
            for n in group:
                own = [r for v, r in zip(rows, results, strict=True) if v.node_id == n]
                sets.append(VerifiedSet(n, own, elapsed))
        shared = sum(s.shared for s in sets)
        self._ledger(
            LedgerCommand.VERIFICATION_RUN,
            target_id=task_id,
            payload={
                "passed": all(s.passed for s in sets),
                "count": sum(len(s.results) for s in sets),
                "cached": sum(r.cached for s in sets for r in s.results),
                **({"shared": shared} if shared else {}),
                "seconds": round(wall, 1),
            },
        )
        return sets

    def record_results(
        self,
        rows: list[NodeVerification],
        results: list[VerificationResult],
        ran_by: str | None = None,
    ) -> None:
        """One stored result per row, `results` in `rows`' order, each with the commit it read,
        whether that commit holds work of its node's own branch, and the row's own start and
        seconds. `ran_by` names who ran them, the actor when none is given."""
        ran_at = datetime.now(tz=UTC)
        own: dict[tuple[str, str | None], bool] = {}
        records = []
        for row, result in zip(rows, results, strict=True):
            sha = result.commit_sha
            if (row.node_id, sha) not in own:
                own[row.node_id, sha] = sha is not None and self._holds_own_work(row.node_id, sha)
            records.append(
                VerificationRecord(
                    node_id=row.node_id,
                    row_key=row.row_key,
                    commit_sha=sha,
                    on_own_branch=own[row.node_id, sha],
                    passed=result.passed,
                    timed_out=result.timed_out,
                    ran_at=ran_at,
                    ran_by=ran_by or self.actor,
                    started_at=result.started_at,
                    seconds=result.seconds,
                )
            )
        self.node_repo.add_verification_results(records)

    def _holds_own_work(self, node_id: str, sha: str) -> bool:
        """Whether `sha` holds a commit of `node_id`'s own branch that its base does not: some
        best common ancestor of the two is past the base. With no base to read, any shared
        history counts."""
        repo_dir = self._project_root() / (self._own_repo(node_id, None) or ".")
        own = gitops.rev_parse(repo_dir, self.branch_of(node_id))
        if not own:
            return False
        try:
            base = gitops.rev_parse(repo_dir, self.target_ref(node_id))
        except OperationError:
            base = ""
        shared = subprocess.run(
            ["git", "-C", str(repo_dir), "merge-base", "--all", sha, own],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
        return any(not base or not gitops.is_ancestor(repo_dir, m, base) for m in shared)

    def _own_branch_ref(self, node_id: str, landing: str) -> str | None:
        """`node_id`'s own branch, in its repository or a container's first; None while it does
        not exist, or once `landing` (`<remote>/<landing>` with a remote) holds it."""
        own = self._own_repo(node_id, None)
        repo_dir = self._project_root() / (own or ".")
        remote = ConfigStore(self._project_root()).branches().remote(own)
        branch = self.branch_of(node_id)
        landed = self._landed_at_top(node_id) or gitops.is_ancestor(
            repo_dir, branch, gitops.tracking(remote, landing)
        )
        return branch if gitops.rev_parse(repo_dir, branch) and not landed else None

    def _landed_at_top(self, node_id: str) -> bool:
        """True when `node_id` and every container its code lands through are on their targets:
        the top then holds it as a squashed commit, which its own branch is no ancestor of."""
        while (node := self.node_repo.get_node(node_id)) is not None and node.on_target:
            if (parent := self.landing_parent(node_id)) is None:
                return True
            node_id = parent
        return False

    def _unread(self, node_id: str, repo: str | None, landing: str) -> str | None:
        """Why `node_id` has no ref to read, or None once its landing ref resolves."""
        landed = self.verification_engine.landing_ref(repo, landing)
        if gitops.rev_parse(self._project_root() / (repo or "."), landed):
            return None
        return (
            f"no ref to read {node_id} at in {repo or '.'}: neither {self.branch_of(node_id)} "
            f"nor {landed} resolves, so name one with --ref"
        )
