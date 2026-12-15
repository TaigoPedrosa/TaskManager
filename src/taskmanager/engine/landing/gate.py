"""The gate step: running the gate, attributing a red to the node or the base, the baseline."""

import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Literal

from taskmanager.core.enums import LedgerCommand, NodeKind
from taskmanager.core.models import Job, LedgerEvent
from taskmanager.core.status import JobKind, JobState
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine.claims.verify import Verified
from taskmanager.engine.config import Gate
from taskmanager.engine.gates import GateRun
from taskmanager.engine.landing.jobs import LOCK_WAIT_SECONDS
from taskmanager.engine.landing.stops import Stops
from taskmanager.engine.operations import OperationError
from taskmanager.engine.verification import failed_rows

# The slowest tests a gate-budget decision lists.
BUDGET_SLOWEST = 20
# The green main-gate run of the tip a landing is about to push, kept in the job's result until
# the push stores it as the baseline of the commit it pushed.
GREEN_TIP = "green_tip"


class GateStep(Stops):
    def _gate(self, job: Job) -> str | JobState:
        worktree = Path(self._require_worktree(job))
        which: Literal["main", "parent"]
        gate: Gate | None
        # A test the node adds is red at its target by construction, so a row has no baseline of
        # its own: red on the merge tree is an own defect unless the target fails the same tests.
        sha = gitops.rev_parse(worktree, "HEAD")
        verified = self._verified(job, sha)
        job.result["own_verify"] = verified.report
        self._keep_verify(job, sha, verified)
        if not verified.passed and not self._advisory(job.node_id):
            if verified.timed_out:
                return self._needs_agent(job, "verify timeout", report=verified.report)
            return self._own_red(job, verified)
        if self._at_top(job):
            which = "main"
            gate = self._gate_config(job.repo, which)
            if gate is None:
                return self._needs_agent(
                    job,
                    "no gate",
                    detail=f"repos.{job.repo}.gates.main is not configured (set it with `tm "
                    f'config set repos.{job.repo}.gates.main.command "<command>"`, then `tm job '
                    f"resume {job.id}`): a repository with no main gate cannot land on "
                    f"{job.target}",
                )
        else:
            which = "parent"
            gate = self._gate_config(job.repo, which)
            if gate is None:
                return "push"
        if not gate.names_failures():
            return self._needs_agent(
                job,
                "no gate",
                detail=f"repos.{job.repo}.gates.{which} declares neither junit nor "
                "failing_pattern, so no red it runs can be attributed (set one with `tm config "
                f'set repos.{job.repo}.gates.{which}.failing_pattern "<pattern>"`, then `tm job '
                f"resume {job.id}`)",
            )
        job.result.pop(GREEN_TIP, None)
        with self._part(job, "gate_tip") as part:
            tip = self._run_gate(gate, job, worktree, "tip")
            part.ok, part.timed_out = tip.exit_code == 0, tip.timed_out
        if tip.timed_out:
            return self._gate_timeout(job, gate, "tip run", tip)
        if tip.no_tests:
            return self._ran_none(job, gate, tip)
        if tip.exit_code == 0:
            return self._green(job, which, gate, worktree, tip)
        return self._attribute(job, gate, worktree, tip)

    def _keep_verify(self, job: Job, sha: str, verified: Verified) -> None:
        log = self._log(job)
        log.parent.mkdir(parents=True, exist_ok=True)
        state = "green" if verified.passed else "red"
        with log.open("a", encoding="utf-8") as out:
            out.write(f"=== verify {sha} {state} ===\n{verified.full}\n")

    def _own_red(self, job: Job, verified: Verified) -> str | JobState:
        """A red own row is the node's defect unless every row that failed names failing tests
        and each of them fails at the untouched target too, which is the target's red."""
        which: Literal["main", "parent"] = "main" if self._at_top(job) else "parent"
        gate = self._gate_config(job.repo, which)
        own = (
            f"own verifications red at the merge (full output: {self._log(job)}, run "
            f"verify):\n{verified.report}"
        )
        if gate is None or gate.rerun is None:
            return self._own_defect(job, own)
        named = [
            gates.failing_ids(output, gate.failing_pattern) for output in failed_rows(verified.full)
        ]
        ids = frozenset().union(*named)
        if not named or not all(named):
            return self._own_defect(job, own)
        at_base = self._base_rerun(job, gate, ids)
        if isinstance(at_base, JobState):
            return at_base
        if at_base is None:
            return self._own_defect(job, own)
        shared = ids & (at_base.failing or frozenset())
        if shared != ids:
            added = ", ".join(sorted(ids - shared))
            return self._own_defect(
                job, f"{own}\nred at the merge and green on {job.target}: {added}"
            )
        job.result["shared_failing"] = sorted(shared)
        return self._needs_agent(
            job,
            "target red",
            detail=f"the node's own verifications fail only tests that {job.target} at "
            f"{str(job.result['base_sha'])[:12]} fails too: {', '.join(sorted(shared))}",
            report=verified.report,
        )

    def prove(self, spec_id: str, repo: str, ref: str | None = None) -> tuple[GateRun, str]:
        """Runs `repo`'s main gate in a detached tree of `ref` (the head of the branch the spec
        lands on unless given), rendered as the spec's own landing renders it, and stores the run
        as the baseline a landing of the spec would key; the run and the commit it ran at."""
        claims = self.claims
        if claims.node(spec_id).kind != NodeKind.SPEC:
            raise OperationError(f"{spec_id} is not a spec", 400)
        gate = self._gate_config(repo, "main")
        if gate is None or not gate.names_failures():
            raise OperationError(
                f"repos.{repo}.gates.main is not configured with a junit report or a "
                "failing_pattern, so no run of it can be attributed",
                409,
            )
        if ref is None:
            ref = claims.ops.top_ref(repo, claims.fetched_top(spec_id, repo))
        repo_dir = self.root / repo
        sha = gitops.rev_parse(repo_dir, ref)
        if not sha:
            raise OperationError(f"{ref} does not resolve in {repo}", 409)
        cone = claims.sparse_dirs(spec_id, repo)
        job = Job(
            id=f"gate-run-{uuid.uuid4().hex[:8]}",
            kind=JobKind.LAND,
            node_id=spec_id,
            repo=repo,
            target=claims.target_of(spec_id, repo),
        )
        worktree = self._worktree_path(job)
        self._cut(job, repo_dir, worktree, sha, cone)
        try:
            run = self._run_gate(gate, job, worktree, "base")
        finally:
            self._discard(job, worktree)
        # A timeout or a crash outside the tests names no failing set and proves nothing.
        if run.exit_code == 0 or run.failing is not None:
            self.cache.put_baseline(repo, sha, gates.baseline_key(gate, cone), run)
        return run, sha

    def _ran_none(self, job: Job, gate: Gate, tip: GateRun) -> JobState:
        """A tip that ran no test, red or green, is the node's own defect where the base ran
        tests, and no verdict on it where the base ran none either."""
        base = self._baseline(job, gate)
        if base.timed_out:
            return self._gate_timeout(job, gate, "base run", base)
        if base.no_tests:
            return self._no_tests(job, tip=tip, base=base)
        return self._own_defect(
            job,
            f"the gate ran no test at the tip ({tip.no_tests}), where {job.target} at "
            f"{str(job.result['base_sha'])[:12]} ran {base.tests_ran} tests (full output: "
            f"{self._log(job)}):\n{tip.tail}",
        )

    def _attribute(self, job: Job, gate: Gate, worktree: Path, tip: GateRun) -> str | JobState:
        """A red tip's failing ids, rerun where `rerun` is set and few enough failed: a flaky id
        leaves the set, and the rest rerun at the base; otherwise the full base runs."""
        base: GateRun | None = None
        failing = tip.failing or frozenset()
        if gate.rerun and 0 < len(failing) <= gates.RERUN_MAX:
            again = self._rerun(job, gate, worktree, failing)
            if isinstance(again, JobState):
                return again
            if again is not None:
                flaky = sorted(
                    i for i, failed in gates.outcomes(again, failing).items() if not failed
                )
                if flaky:
                    self._ledger_flaky(job, flaky)
                    failing = failing - set(flaky)
                    if not failing:
                        return "push"
                    tip = replace(tip, failing=failing)
            at_base = self._base_rerun(job, gate, failing)
            if isinstance(at_base, JobState):
                return at_base
            base = at_base
        if base is None:
            base = self._baseline(job, gate)
            if base.timed_out:
                return self._gate_timeout(job, gate, "base run", base)
            if base.no_tests:
                return self._no_tests(job, base=base)
        verdict = gates.attribute(tip, base)
        if verdict == "push":
            return "push"
        if verdict == "own_defect":
            added = sorted((tip.failing or frozenset()) - (base.failing or frozenset()))
            why = f"adding {', '.join(added)}" if added else f"green on {job.target}"
            return self._own_defect(
                job, f"gate red at the tip, {why} (full output: {self._log(job)}):\n{tip.tail}"
            )
        if verdict == "red_target":
            return self._park_red_target(job, gate, base)
        return self._needs_agent(
            job,
            "unattributed",
            detail=f"full gate output of both runs: {self._log(job)}",
            tip=tip.tail,
            base=base.tail,
        )

    def _green(
        self,
        job: Job,
        which: Literal["main", "parent"],
        gate: Gate,
        worktree: Path,
        tip: GateRun,
    ) -> str | JobState:
        """A green tip still answers for its times: a run over `budget` asks the owner, and a
        test over `test_budget` in a file this landing changes, still over it alone, is the
        node's own defect."""
        if tip.seconds > gate.budget:
            self.claims.gate_over_budget(
                job.repo,
                which,
                gitops.rev_parse(worktree, "HEAD"),
                tip.seconds,
                gate.budget,
                gates.slowest(tip, BUDGET_SLOWEST),
            )
        changed = set(gitops.changed_files(worktree, str(job.result["base_sha"]), "HEAD"))
        slow = {
            c.id
            for c in tip.cases
            if c.seconds > gate.test_budget and c.id.split("::", 1)[0] in changed
        }
        if which == "main":
            job.result[GREEN_TIP] = {"tests_ran": tip.tests_ran}
        if not slow or not gate.rerun:
            return "push"
        alone = self._rerun(job, gate, worktree, slow)
        if isinstance(alone, JobState):
            return alone
        if alone is None:
            return "push"
        seconds = {key: case.seconds for case in alone.cases for key in (case.id, case.name)}
        over = sorted((i, seconds[i]) for i in slow if seconds.get(i, 0.0) > gate.test_budget)
        if not over:
            return "push"
        return self._own_defect(
            job,
            "\n".join(
                f"gate green, but {i} ran {s:.1f} s alone, over test_budget {gate.test_budget} s"
                for i, s in over
            ),
        )

    def _rerun(
        self,
        job: Job,
        gate: Gate,
        worktree: Path,
        ids: frozenset[str] | set[str],
        where: Literal["tip", "base"] = "tip",
    ) -> GateRun | JobState | None:
        """The gate's `rerun` over `ids` in `worktree`; None when it could not run them."""
        assert gate.rerun is not None
        listed = gates.write_failing(worktree, ids)
        command = gates.render(
            gate.rerun,
            worktree=str(worktree),
            node=job.node_id,
            repo=job.repo,
            target=job.target,
            failing=str(listed),
        )
        with self._part(job, "gate_rerun") as part:
            run = self._run_gate(gate, job, worktree, "rerun", command)
            part.ok, part.timed_out = run.exit_code == 0, run.timed_out
        if run.timed_out:
            return self._gate_timeout(job, gate, f"{where} rerun", run)
        return None if gates.could_not_run(run) else run

    def _base_rerun(self, job: Job, gate: Gate, ids: frozenset[str]) -> GateRun | JobState | None:
        """Which of `ids` fail at the untouched target, as a base run reads: an id the rerun
        reports nothing for is absent there, so it passes. None when the rerun could not run,
        so the full base runs instead. Never cached: a baseline is a full run."""
        rerun = frozenset(i for i in ids if not i.startswith(gates.TIP_ONLY))
        if not rerun:
            return GateRun(0, frozenset(), "")
        sha = str(job.result["base_sha"])
        worktree = self._worktree_path(job, "base")
        self._cut(
            job, self._dir(job), worktree, sha, gitops.cone_of(Path(self._require_worktree(job)))
        )
        try:
            run = self._rerun(job, gate, worktree, rerun, "base")
        finally:
            self._discard(job, worktree)
        if not isinstance(run, GateRun):
            return run
        failed = frozenset(i for i, red in gates.outcomes(run, rerun).items() if red)
        return GateRun(1 if failed else 0, failed, run.tail)

    def _ledger_flaky(self, job: Job, ids: list[str]) -> None:
        ops = self.claims.ops
        ops.ledger_repo.append(
            LedgerEvent(
                actor_id=ops.actor,
                command=LedgerCommand.GATE_FLAKY,
                target_id=job.node_id,
                payload={"job": job.id, "repo": job.repo, "ids": ids},
            )
        )

    def _baseline(self, job: Job, gate: Gate, at: str | None = None) -> GateRun:
        """The gate at the untouched target sha (or at `at`, another commit of the repository),
        run once per (repo, sha, gate): a landing that finds another's run under way waits for
        its result instead of running its own."""
        with self._part(job, "gate_base") as part:
            run, part.served = self._base_run(job, gate, at)
            part.ok, part.timed_out = run.exit_code == 0, run.timed_out
        return run

    def _base_run(
        self, job: Job, gate: Gate, at: str | None
    ) -> tuple[GateRun, Literal["ran", "cached", "waited"]]:
        sha = at or str(job.result["base_sha"])
        cone = gitops.cone_of(Path(self._require_worktree(job)))
        key = gates.baseline_key(gate, cone)
        lock = f"baseline/{sha}/{key}"
        deadline = time.monotonic() + gate.timeout + LOCK_WAIT_SECONDS
        waited = False
        while not self.jobs.acquire_branch(job.repo, lock, job.id):
            cached = self._cached(job, gate, sha, key)
            if cached is not None:
                return self._served(job, sha, cached), "waited" if waited else "cached"
            if time.monotonic() > deadline:
                break
            self.sleep(1)
            waited = True
        try:
            cached = self._cached(job, gate, sha, key)
            if cached is not None:
                return self._served(job, sha, cached), "waited" if waited else "cached"
            worktree = self._worktree_path(job, "base")
            self._cut(job, self._dir(job), worktree, sha, cone)
            try:
                run = self._run_gate(gate, job, worktree, "base")
            finally:
                self._discard(job, worktree)
            # A timeout or a crash outside the tests names no failing set; cached, it would answer
            # every later landing on this sha as unattributed until the target moves.
            if run.exit_code == 0 or run.failing is not None:
                self.cache.put_baseline(job.repo, sha, key, run)
            return run, "ran"
        finally:
            self._release_branch(job.repo, lock, job.id)

    def _cached(self, job: Job, gate: Gate, sha: str, key: str) -> GateRun | None:
        """The stored baseline, unless it was stored before baselines kept their count and the
        gate counts tests: whether that base ran any is unknown, so it runs again."""
        cached = self.cache.get_baseline(job.repo, sha, key)
        if cached is not None and cached.tests_ran is None and gates.counts_tests(gate):
            return None
        return cached

    def _served(self, job: Job, sha: str, run: GateRun) -> GateRun:
        """A baseline another landing ran wrote its whole output to that job's log; this job's log
        gets the tail the cache kept, so the reader of the unattributed detail finds both runs."""
        if run.exit_code != 0:
            gates.keep_output(
                self._log(job), f"base {sha} (run by another landing, tail only)", run.tail
            )
        return run

    def _run_gate(
        self,
        gate: Gate,
        job: Job,
        worktree: Path,
        which: Literal["tip", "base", "rerun"] = "tip",
        command: str | None = None,
    ) -> GateRun:
        """Runs the gate, or `command` in its place, and records its seconds and tests in
        `gate_runs` and the job's `gate_times`, which its `:merge` line reads."""
        run = gates.run_gate(
            command or self._render(gate, job, worktree),
            worktree,
            gate.timeout,
            gate.junit,
            gate.tests_ran,
            gate.failing_pattern,
            self._log(job),
            f"{which} {gitops.rev_parse(worktree, 'HEAD')}",
            self.config.wrapper(),
        )
        self.cache.put_gate_run(
            job.repo,
            gitops.tree_of(worktree, "HEAD"),
            gates.template_hash(gate),
            which,
            run,
            gates.slowest(run),
        )
        job.result.setdefault("gate_times", []).append(
            f"gate {which}: {run.seconds:.1f} s, {len(run.cases)} tests"
        )
        return run

    def _no_tests(
        self, job: Job, tip: GateRun | None = None, base: GateRun | None = None
    ) -> JobState:
        """Stops on a gate run that ran no test: the merge's in a sync; in a landing the
        base's, beside the tip's when that ran none either."""
        said = []
        if tip is not None:
            said.append(f"at the tip, {tip.no_tests}")
        if base is not None:
            said.append(f"at {job.target} {str(job.result['base_sha'])[:12]}, {base.no_tests}")
        tails = {side: run.tail for side, run in (("tip", tip), ("base", base)) if run is not None}
        return self._needs_agent(
            job,
            "no tests",
            detail=f"the gate ran no test ({'; '.join(said)}): a gate that ran no tests is no "
            f"verdict, red or green (fix the gate's command, report or tests_ran in "
            f"repos.{job.repo}.gates, then `tm job resume {job.id}`)",
            **tails,
        )

    def _gate_timeout(self, job: Job, gate: Gate, where: str, run: GateRun) -> JobState:
        """A run killed at its timeout finished nothing, so whatever it counted is no verdict on
        the code; the resume runs the gate again."""
        side = "base" if where.startswith("base") else "tip"
        return self._needs_agent(
            job,
            "gate timeout",
            detail=f"the {where} ran past {gate.timeout} s (full output: {self._log(job)})",
            **{side: run.tail},
        )
