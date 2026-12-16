"""A command a step runs as a detached job: its runner keeps the step's lease alive while the
command runs, and stops the command once the claim it started under no longer holds the lease.

`python -m taskmanager.engine.command run <job> --root <root>` is the runner, launched the way a
landing's is: its own session, its output and the command's in `.taskmanager/jobs/<job>.log`.
"""

import argparse
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from taskmanager.core.models import Job, Lease
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.connection import PatienceEnded, StateSchemaTooNew, patient, stop_waiting
from taskmanager.db.utils import lease_alive
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError

# Far inside any lease's TTL, as a landing runner beats.
HEARTBEAT_SECONDS = 30
# The claim's token reaches the runner here, never on its command line, which `ps` shows anyone,
# nor in the job row, which `tm job status` and the web print.
TOKEN_ENV = "TM_COMMAND_TOKEN"
_logger = logging.getLogger(__name__)


class CommandJobs:
    def __init__(
        self, root: Path, claims: Claims, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self.root = root
        self.sleep = sleep
        self.claims = claims
        self.jobs = claims.jobs

    def start(self, node_id: str, lease: Lease, command: list[str], cwd: Path) -> str:
        """A running command job on `node_id` under `lease`, its runner launched; returns its id.
        The caller has checked that `lease` is the live claim it holds."""
        job = self.jobs.create(
            Job(
                kind=JobKind.COMMAND,
                node_id=node_id,
                repo=self.claims.node(node_id).target_repo or ".",
                target=lease.branch_name,
                state=JobState.RUNNING,
                step=lease.action,
                result={"command": command, "cwd": str(cwd)},
            )
        )
        try:
            self._launch(job, lease.token)
        except OSError as exc:
            self._end(job, JobState.FAILED, error=f"could not launch its runner: {exc}")
            raise OperationError(f"job {job.id} could not launch its runner: {exc}", 500) from exc
        return job.id

    def _launch(self, job: Job, token: str) -> None:
        log = self._log(job)
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            # The runner records its own pid: a write from here could race its first beat.
            subprocess.Popen(
                [sys.executable, "-m", "taskmanager.engine.command", "run", job.id]
                + ["--root", str(self.root)],
                cwd=self.root,
                env={**os.environ, TOKEN_ENV: token},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def _log(self, job: Job) -> Path:
        return self.root / ".taskmanager" / "jobs" / f"{job.id}.log"

    def run(self, job_id: str, token: str) -> JobState:
        """Runs job `job_id`'s command to its end, beating the lease of the claim `token` names
        every `HEARTBEAT_SECONDS`; returns the state the job ended in."""
        job = self.jobs.get(job_id)
        if job is None:
            raise OperationError(f"job '{job_id}' not found", 404)
        if job.state != JobState.RUNNING:
            return job.state
        job.pid = os.getpid()
        # A step that ended before its runner started leaves nothing to run.
        why = self._beat(job, token)
        if why is not None:
            return self._end(job, JobState.EXPIRED, stopped=why)
        env = {k: v for k, v in os.environ.items() if k != TOKEN_ENV}
        try:
            proc = subprocess.Popen(
                [*self.claims.config.wrapper(), *job.result["command"]],
                cwd=job.result["cwd"],
                env=env,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            return self._end(job, JobState.FAILED, error=f"could not start the command: {exc}")
        try:
            while True:
                try:
                    code = proc.wait(timeout=HEARTBEAT_SECONDS)
                except subprocess.TimeoutExpired:
                    why = self._beat(job, token)
                    if why is None:
                        continue
                    proc.terminate()
                    proc.wait()
                    return self._end(job, JobState.EXPIRED, stopped=why)
                state = JobState.SUCCEEDED if code == 0 else JobState.FAILED
                return self._end(job, state, exit_code=code)
        except SystemExit, KeyboardInterrupt:
            self._end(job, JobState.FAILED, error="its runner was stopped")
            raise
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait()

    def _beat(self, job: Job, token: str) -> str | None:
        """None once the lease of the claim `token` names is renewed and the job is still live;
        otherwise why the command stops. A locked database is one missed beat, not the end."""
        try:
            job.heartbeat = datetime.now(tz=UTC)
            if not self.jobs.update(job):
                return f"job {job.id} was ended"
            lease = self.claims.runtime.get_lease(job.node_id)
            if lease is None:
                return f"No live lease on {job.node_id}"
            # Pinned to the claim it started under: a successor's lease is never extended.
            self.claims.own(job.node_id, lease, None, token)
        except (OperationError, StateSchemaTooNew) as exc:
            return str(exc)
        except sqlite3.Error:
            _logger.exception("heartbeat for %s failed", job.node_id)
        return None

    def _end(self, job: Job, state: JobState, **result: object) -> JobState:
        """Writes the job's end while it still runs; otherwise the state another writer ended it
        in, such as the expiry its step's end wrote. A held write lock is waited out while the job
        runs and its lease lives; once either ends, nothing is written."""
        job.state = state
        job.result.update(result)
        job.heartbeat = datetime.now(tz=UTC)
        try:
            with patient(lambda: self._wanted(job), self.sleep):
                if self.jobs.set_state(job, {JobState.RUNNING}):
                    return state
                current = self.jobs.get(job.id)
        except PatienceEnded:
            return state
        except StateSchemaTooNew:
            # A newer tm owns the estate now; its sweep ends the row once this runner is gone.
            return state
        return current.state if current is not None else state

    def _wanted(self, job: Job) -> bool:
        stored = self.jobs.get(job.id)
        lease = self.claims.runtime.get_lease(job.node_id)
        return (
            stored is not None
            and stored.state == JobState.RUNNING
            and lease is not None
            and lease_alive(lease.ttl_seconds, lease.last_heartbeat, datetime.now(tz=UTC))
        )


def _terminate(signum: int, _frame: object) -> None:
    stop_waiting()
    sys.exit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m taskmanager.engine.command")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run a step's command job to its end")
    run.add_argument("job_id")
    run.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    # `finally` blocks run only if the SIGTERM of an ended step stops the process as an exit.
    signal.signal(signal.SIGTERM, _terminate)
    root = args.root.resolve()
    claims = Claims.open(root)
    try:
        CommandJobs(root, claims).run(args.job_id, os.environ.get(TOKEN_ENV, ""))
    finally:
        claims.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
