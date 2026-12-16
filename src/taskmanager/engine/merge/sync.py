"""Sync jobs: gating and moving each pair of a sync."""

from pathlib import Path

from taskmanager.core.models import Job
from taskmanager.core.status import JobState
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine.config import Gate
from taskmanager.engine.gates import GateRun
from taskmanager.engine.merge.gate import GateStep
from taskmanager.engine.merge.push import PushStep
from taskmanager.engine.operations import OperationError


class SyncStep(PushStep, GateStep):
    def _sync(self, job: Job) -> JobState:
        units = job.result["units"]
        while int(job.result["done"]) < len(units):
            source, target, repo, gate = units[int(job.result["done"])]
            job.repo, job.target, job.result["source"] = repo, target, source
            stopped = self._sync_unit(job, gate)
            if stopped is not None:
                return stopped
            job.result["done"] = int(job.result["done"]) + 1
            job.result.pop("push_tries", None)
            job.result.pop("conflicted", None)
            job.step = "start"
            if not self.jobs.update(job):
                return self._state(job)
        if not self._end(job, JobState.SUCCEEDED):
            return self._state(job)
        self.claims.sync_done(
            job.node_id,
            [(s, t, r, bool(g)) for s, t, r, g in units],
            {int(i): str(sha) for i, sha in job.result.get("resolved", {}).items()},
        )
        return JobState.SUCCEEDED

    def _sync_unit(self, job: Job, gated: bool) -> JobState | None:
        """Merges the source into one branch in one repository, gates it with the repository's
        `parent` gate when the unit is `gated` and one is configured, and moves the branch by
        compare-and-swap. None when the unit is done."""
        repo_dir, source = self._dir(job), str(job.result["source"])
        while True:
            if job.step == "start":
                if gitops.is_ancestor(repo_dir, source, job.target):
                    return None
                if job.target == self.claims.branch_of(job.node_id):
                    # The move below is refused under a checkout with uncommitted changes.
                    self.claims.set_aside(job.node_id, job.repo, job.target)
                base = gitops.rev_parse(repo_dir, f"refs/heads/{job.target}")
                worktree = self._worktree_path(job)
                self._cut(
                    job, repo_dir, worktree, base, self.claims.sparse_dirs(job.node_id, job.repo)
                )
                job.worktree = str(worktree)
                job.result["base_sha"] = base
                subject = f"merge({job.node_id}): sync {source} into {job.target}"
                # The squash that carried the branch's work onto the source is its own landing's,
                # not this node's.
                landed = self.jobs.list_jobs(None, {JobState.SUCCEEDED})
                since = self._squash_tip(job, landed, job.target, source)
                if not self._merge(job, worktree, source, subject, since):
                    job.result["conflicted"] = True
                    return self._needs_agent(job, "conflict")
                job.step = "gate"
            elif job.step == "gate":
                gate = self._gate_config(job.repo, "parent") if gated else None
                if gate is not None:
                    worktree = Path(self._require_worktree(job))
                    run = self._run_gate(gate, job, worktree)
                    if run.timed_out:
                        return self._gate_timeout(job, gate, "tip run", run)
                    if run.no_tests:
                        return self._no_tests(job, tip=run)
                    if run.exit_code != 0:
                        return self._red_merge(job, gate, run)
                job.step = "push"
            else:
                moved = self._move_branch(
                    job, Path(self._require_worktree(job)), "done", "push", "gate"
                )
                if isinstance(moved, JobState):
                    return moved
                if moved == "done":
                    self._remove_worktree(job)
                    own = job.target == self.claims.branch_of(job.node_id)
                    if job.result.get("conflicted") and own:
                        resolved = job.result.setdefault("resolved", {})
                        resolved[str(job.result["done"])] = self._merge_commit(job)
                    return None
                job.step = moved
            job.heartbeat = self.clock()
            if not self.jobs.update(job):
                return self._state(job)

    def _merge_commit(self, job: Job) -> str:
        """The sync's merge commit on the branch it moved: the first commit on its first-parent
        line past where the job cut it, since a resolution concludes the merge in progress."""
        span = f"{job.result['base_sha']}..refs/heads/{job.target}"
        return gitops.rev_list(self._dir(job), span, "--first-parent")[-1]

    def _red_merge(self, job: Job, gate: Gate, tip: GateRun) -> JobState:
        """A red merge goes to an agent for the failures neither parent has; a failure a parent
        already has is the owner's to rule on, and an agent could only chase it."""
        repo_dir, source = self._dir(job), str(job.result["source"])
        shas = {
            job.target: str(job.result["base_sha"]),
            source: gitops.rev_parse(repo_dir, source),
        }
        parents: dict[str, GateRun] = {}
        for name, sha in shas.items():
            run = self._baseline(job, gate, sha)
            if run.timed_out:
                return self._gate_timeout(job, gate, "base run", run)
            parents[name] = run
        split = gates.parent_failures(tip, parents)
        if split is None:
            return self._red_for_agent(job, tip)
        new, inherited = split
        if new:
            return self._red_for_agent(job, tip, sorted(new))
        asked = self._ask_owner(
            job, {name: (shas[name], sorted(ids)) for name, ids in inherited.items()}
        )
        return self._needs_agent(job, "parent red", detail=f"waiting on {asked}", tip=tip.tail)

    def _red_for_agent(self, job: Job, tip: GateRun, added: list[str] | None = None) -> JobState:
        named = f"the merge adds {', '.join(added)}: " if added else ""
        return self._needs_agent(
            job,
            "red",
            detail=f"{named}full gate output: {self._log(job)}",
            tip=tip.tail,
        )

    def _ask_owner(self, job: Job, held: dict[str, tuple[str, list[str]]]) -> str:
        """The decision naming each parent's commit and the failures it already has, holding the
        node's landing; one per pair of parent commits, so a resumed job finds it again."""
        context = "\n".join(
            f"{name} at {sha}:\n" + "\n".join(f"  {i}" for i in ids)
            for name, (sha, ids) in held.items()
        )
        slug = f"sync-red-{job.node_id}-" + "-".join(sha[:12] for sha, _ in held.values())
        try:
            return self.claims.ops.add_decision(
                f"The merge of {job.result['source']} into {job.target} in {job.repo} fails "
                "tests a parent already fails; who fixes them?",
                slug=slug,
                context=context,
                options=[
                    "fixed|The cause is fixed|the next sync agent resumes the job",
                    "abandon|Abandon the node|the parked job is expired first|abandon",
                ],
                blocks_merge=[job.node_id],
            )
        except OperationError as exc:
            return f"decision-{slug} ({exc})"
