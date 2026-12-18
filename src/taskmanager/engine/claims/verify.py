"""Running a node's verifications against a ref."""

from dataclasses import replace
from typing import NamedTuple

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import Status
from taskmanager.engine.claims.core import ClaimsCore
from taskmanager.engine.verification import brief_report, full_report


class Verified(NamedTuple):
    passed: bool
    report: str
    full: str
    timed_out: bool = False


class ClaimsVerify(ClaimsCore):
    def verify(
        self, node_id: str, ref: str, repo: str | None = None, ran_by: str | None = None
    ) -> Verified:
        """The node's verifications at `ref` (a container's: every descendant task's), limited to
        `repo` when given, their results stored as run by `ran_by`. An empty set passes and says
        so."""
        checks, repo_for = self.verification_rows(node_id)
        if repo is not None:
            checks = [v for v in checks if repo_for[v.node_id] == repo]
        if not checks:
            empty = f"no verifications to run at {ref}: an empty set passes"
            return Verified(True, empty, empty)
        results = self.ops.verification_engine.verify_all(
            checks,
            repo_for,
            ref,
            timeout=self.config.verify_timeout,
            jobs=self.config.verify_jobs,
            budget=self.config.verify_budget,
        )
        self.ops.record_results(checks, results, ran_by)
        if self.is_container(self.node(node_id)):
            # A row's label names its node; the first `: ` of a line still starts its output.
            results = [
                replace(r, target_path=f"[{v.node_id}] {r.target_path}")
                for v, r in zip(checks, results, strict=True)
            ]
        return Verified(
            all(r.passed for r in results),
            brief_report(results),
            full_report(results),
            any(r.timed_out for r in results),
        )

    def replace_verification(
        self,
        node_id: str,
        verification_id: int,
        verification_type: VerificationType,
        target: str,
        pattern: str | None,
        finding: int,
        options: str | None = None,
        agent: str | None = None,
        token: str | None = None,
    ) -> NodeVerification:
        """Rewrites one row of the node the fix step holds, for the finding it answers."""
        _, lease = self._held(node_id, (Status.FIXING,), agent, token)
        with self.nodes.transaction():
            self._still_held(node_id, lease, agent, token)
            return self.ops.replace_verification(
                node_id, verification_id, verification_type, target, pattern, finding, options
            )
