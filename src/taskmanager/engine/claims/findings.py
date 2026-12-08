"""A node's findings and notes, and the answers to its findings."""

import hashlib
import json

from taskmanager.core.models import Finding, Lease, Note
from taskmanager.core.status import Action, FindingState, Severity, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims.core import _INVESTIGATION_NOTE, ClaimsCore
from taskmanager.engine.operations import OperationError


def _hash_of(findings: list[Finding]) -> str:
    # Without `tip`, set once at filing, and the ruling, which the owner sets and whose state and
    # severity changes the hash still reads: a review claimed before either was kept reads the
    # same hash at its close, so its findings still read as unchanged.
    rows = [f.model_dump(mode="json", exclude={"tip", "ruling", "ruled_by"}) for f in findings]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def _same_place(at: str) -> str:
    return " ".join(at.split()).casefold()


def _refuse_ruled(finding: Finding, doing: str) -> None:
    if finding.ruled_by is not None:
        raise OperationError(
            f"{finding.node_id} #{finding.number} was ruled {finding.ruling} by "
            f"{finding.ruled_by}: the owner's ruling stands, so {doing}",
            409,
        )


def _same_claim(at: str, breaks: str) -> tuple[str, str]:
    """A finding's identity: where it is and what breaks, read past case and spacing."""
    return " ".join(at.split()).casefold(), " ".join(breaks.split()).casefold()


def filed_tips(claims: ClaimsCore, node_id: str, landed: bool = False) -> dict[str, str] | None:
    """The commit each of `node_id`'s repositories holds at the ref a finding is filed against:
    its branch, or for a review of landed code, the target it landed on."""
    tips: dict[str, str] = {}
    for repo in claims.repos_of(node_id):
        ref = claims.target_ref(node_id, repo) if landed else claims.branch_of(node_id)
        if sha := gitops.rev_parse(claims.root / repo, ref):
            tips[repo] = sha
    return tips or None


class ClaimsFindings(ClaimsCore):
    def add_finding(
        self,
        node_id: str,
        severity: Severity,
        at: str,
        breaks: str,
        agent: str | None = None,
        token: str | None = None,
    ) -> Finding:
        if not at.strip() or not breaks.strip():
            raise OperationError("a finding names where it is (--at) and what breaks (--breaks)")
        held, lease = self._held(node_id, (Status.REVIEWING,), agent, token)
        tip = filed_tips(self, node_id, held.claimed_from == Status.LANDED)
        with self.nodes.transaction():
            self._still_held(node_id, lease, agent, token)
            same = _same_claim(at, breaks)
            for f in self.nodes.get_findings(node_id):
                if _same_place(f.at) == same[0]:
                    _refuse_ruled(f, f"no review files at {f.at} again")
                if _same_claim(f.at, f.breaks) == same:
                    raise OperationError(
                        f"{node_id} already holds this finding as #{f.number} ({f.state.value}): "
                        + (
                            "it stands as filed"
                            if f.state == FindingState.OPEN
                            else f"`tm finding reopen {node_id} {f.number}` when it still holds"
                        ),
                        409,
                    )
            found = self.nodes.add_finding(
                Finding(node_id=node_id, severity=severity, at=at, breaks=breaks, tip=tip)
            )
        self._ledger("finding add", node_id, {"number": found.number, "severity": severity.value})
        return found

    def add_note(
        self, node_id: str, text: str, agent: str | None = None, token: str | None = None
    ) -> Note:
        if not text.strip() or "\n" in text.strip():
            raise OperationError("a note is one line of text")
        lease = self.runtime.get_lease(node_id)
        # A landing or a sync holds the node at its own status, so the lease names the step.
        if lease is not None and lease.action in (Action.MERGE, Action.SYNC):
            held = self.node(node_id)
            self.own(node_id, lease, agent, token)
        else:
            held, lease = self._held(
                node_id, (Status.IMPLEMENTING, Status.FIXING, Status.INVESTIGATING), agent, token
            )
        text = text.strip()
        if held.status == Status.INVESTIGATING:
            text = _INVESTIGATION_NOTE + text
        with self.nodes.transaction():
            self._still_held(node_id, lease, agent, token)
            added = self.nodes.add_note(Note(node_id=node_id, text=text))
        self._ledger("note add", node_id, {"number": added.number})
        return added

    def answer_finding(
        self,
        node_id: str,
        number: int,
        state: FindingState,
        answer: str,
        agent: str | None = None,
        token: str | None = None,
    ) -> None:
        """Closes finding `number` with the commit that fixed it, or disputes it with the evidence
        that refutes it: the implement or fix step holding `node_id` answers its findings, and the
        fix step of its container answers those left open by a completed child."""
        if Status(self.node(node_id).status) == Status.COMPLETED:
            holder, lease = self._containers_fix(node_id, number, agent, token)
        else:
            holder = node_id
            _, lease = self._held(node_id, (Status.IMPLEMENTING, Status.FIXING), agent, token)
        filed = next((f for f in self.nodes.get_findings(node_id) if f.number == number), None)
        if state == FindingState.CLOSED:
            answer = self._closing_commit(holder, answer, filed)
        elif not answer.strip():
            raise OperationError("a dispute carries the evidence that refutes the finding")
        elif filed is not None:
            _refuse_ruled(filed, "it is not disputed again")
        self._set_finding(node_id, number, state, answer, lease, agent, token, holder)

    def _containers_fix(
        self, node_id: str, number: int, agent: str | None, token: str | None
    ) -> tuple[str, Lease]:
        """The container whose live fix lease answers `number` of its completed child `node_id`:
        the brief of that fix lists the child's open findings as its own."""
        if not any(
            f.number == number and f.state == FindingState.OPEN
            for f in self.nodes.get_findings(node_id)
        ):
            raise OperationError(f"{node_id} is COMPLETED and holds no open finding {number}", 409)
        for parent_id in self.nodes.get_parent_ids(node_id):
            parent = self.node(parent_id)
            lease = self.runtime.get_lease(parent_id)
            if Status(parent.status) == Status.FIXING and lease is not None:
                self.own(parent_id, lease, agent, token)
                return parent_id, lease
        raise OperationError(
            f"{node_id} is COMPLETED: only the fix of its container answers its findings", 409
        )

    def reopen_finding(
        self, node_id: str, number: int, agent: str | None = None, token: str | None = None
    ) -> None:
        """A review that finds an answered finding still holds opens it again."""
        _, lease = self._held(node_id, (Status.REVIEWING,), agent, token)
        for f in self.nodes.get_findings(node_id):
            if f.number == number:
                _refuse_ruled(f, "it stays as ruled")
        self._set_finding(node_id, number, FindingState.OPEN, None, lease, agent, token)

    def ruled_findings(self, node_id: str) -> list[dict[str, object]]:
        """Each of `node_id`'s findings the owner ruled on, for the review that reads them."""
        return [
            {"number": f.number, "ruling": f.ruling.value, "ruled_by": f.ruled_by}
            for f in self.nodes.get_findings(node_id)
            if f.ruling is not None
        ]

    def _set_finding(
        self,
        node_id: str,
        number: int,
        state: FindingState,
        answer: str | None,
        lease: Lease,
        agent: str | None,
        token: str | None,
        holder: str | None = None,
    ) -> None:
        with self.nodes.transaction():
            self._still_held(holder or node_id, lease, agent, token)
            if not self.nodes.answer_finding(node_id, number, state, answer):
                raise OperationError(f"{node_id} has no finding {number}", 404)
        self._ledger("finding " + state.value, node_id, {"number": number, "answer": answer})

    def _findings_hash(self, node_id: str) -> str:
        return _hash_of(self.nodes.get_findings(node_id))

    def _closing_commit(self, node_id: str, ref: str, filed: Finding | None) -> str:
        """The commit `ref` names, when it is on `node_id`'s branch and not yet on its target: a
        commit the target already holds predates the finding, so it cannot have fixed it, and
        neither can one the tip `filed` was filed against already held."""
        branch = self.branch_of(node_id)
        tips = (filed.tip if filed else None) or {}
        for repo in self.repos_of(node_id):
            repo_dir = self.root / repo
            sha = gitops.rev_parse(repo_dir, ref)
            target = self.target_ref(node_id, repo)
            if (
                sha
                and gitops.is_ancestor(repo_dir, sha, branch)
                and not gitops.is_ancestor(repo_dir, sha, target)
            ):
                tip = tips.get(repo)
                if filed is not None and tip and gitops.is_ancestor(repo_dir, sha, tip):
                    raise OperationError(
                        f"{ref!r} is {sha}, which {filed.node_id} #{filed.number} was filed "
                        f"against at tip {tip} in {repo}: close with the commit that fixed it, "
                        "made after that tip"
                    )
                return sha
        raise OperationError(
            f"{ref!r} names no commit on {branch} that its target lacks: close with the fixing "
            "commit"
        )
