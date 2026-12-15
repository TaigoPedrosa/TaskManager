import subprocess
from pathlib import Path

from support.closing import closed_with_test
from taskmanager.core.status import Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.verification import VerificationResult


def tok(claims: Claims, node_id: str) -> str:
    """The token of the lease the node holds now, as the agent that claimed the step passes it."""
    lease = claims.runtime.get_lease(node_id)
    return lease.token if lease is not None else "no-lease"


def job_tok(landing, job_id: str) -> str:
    """The token of the lease the job's node holds now, as the agent a landing was handed to passes it."""
    job = landing.claims.jobs.get(job_id)
    return tok(landing.claims, job.node_id) if job is not None else "no-job"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def worked(claims: Claims, node_id: str, repo: str | None = None) -> str:
    """Commits in the worktree holding `node_id`'s branch, as the step's agent does before it
    closes."""
    repo = repo or claims.node(node_id).target_repo or "."
    branch = f"refs/heads/tm/{node_id}"
    listing = _git(claims.root / repo, "worktree", "list", "--porcelain").split("\n\n")
    [held] = [b for b in listing if f"branch {branch}" in b.splitlines()]
    worktree = Path(held.splitlines()[0].removeprefix("worktree "))
    _git(worktree, "commit", "-q", "--allow-empty", "-m", f"work on {node_id}")
    return _git(worktree, "rev-parse", "HEAD")


def proved(claims: Claims, node_id: str) -> None:
    """Stores a passing result for each row `node_id`'s landing runs, at its branch's tip, for a
    row whose command only holds at the ref the landing reads."""
    rows, repo_for = claims.verification_rows(node_id)
    results = [
        VerificationResult(
            v.id,
            v.target_path,
            v.verification_type,
            True,
            "",
            commit_sha=gitops.rev_parse(
                claims.root / (repo_for[v.node_id] or "."), f"tm/{node_id}"
            ),
        )
        for v in rows
    ]
    claims.ops.record_results(rows, results)


def closed_as_an_agent_does(claims: Claims, node_id: str) -> None:
    """The branch of an implement step holds a commit and every row its landing runs has passed at
    the tip, as the step's agent leaves them before it closes."""
    node = claims.node(node_id)
    if node.status == Status.IMPLEMENTING and node.target_repo is not None:
        base = claims._step_diff_base(node, node.target_repo)
        if not gitops.rev_list(claims.root / node.target_repo, f"{base}..tm/{node_id}"):
            worked(claims, node_id)
    if node.status in (Status.IMPLEMENTING, Status.FIXING):
        proved(claims, node_id)


_OWNED = {
    ("task", "complete"),
    ("task", "release"),
    ("task", "heartbeat"),
    ("task", "review"),
    ("task", "declare"),
    ("finding", "add"),
    ("finding", "close"),
    ("finding", "dispute"),
    ("finding", "reopen"),
    ("note", "add"),
    ("verify", "replace"),
    ("job", "resume"),
}


def owned_args(root, args: tuple[str, ...]) -> tuple[str, ...]:
    """`args` with the claim's `--agent` and `--token` appended when the command is one a claim
    owns and the node holds a lease, as the agent that claimed the step passes them."""
    from taskmanager.cli.common import _claims

    if tuple(args[:2]) not in _OWNED or len(args) < 3 or "--token" in args:
        return args
    claims = closed_with_test(_claims(root))
    node_id = args[2]
    if args[:2] == ("job", "resume"):
        job = claims.jobs.get(node_id)
        node_id = job.node_id if job is not None else node_id
    lease = claims.runtime.get_lease(node_id)
    if lease is None:
        return args
    if args[:2] == ("task", "complete") and "--superseded-by" not in args:
        closed_as_an_agent_does(claims, node_id)
    named = () if "--agent" in args else ("--agent", lease.agent_id)
    return (*args, *named, "--token", lease.token)
