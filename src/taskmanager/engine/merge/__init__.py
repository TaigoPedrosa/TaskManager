"""Merge jobs: tm merges, gates, pushes and verifies a node, as a detached process.

A landing can outlast the command runner's limit, so `tm task start` only records the job and
spawns `python -m taskmanager.engine.merge run <job> --root <root>`. An agent is handed the job
only when it stops at `needs_agent`.
"""

import argparse
import signal
import sys
from pathlib import Path

from taskmanager.db.connection import stop_waiting
from taskmanager.engine.merge.build import BuildStep
from taskmanager.engine.merge.gate import GateStep
from taskmanager.engine.merge.resume import ResumeStep
from taskmanager.engine.merge.sync import SyncStep
from taskmanager.engine.merge.verify import VerifyStep

__all__ = ["MergeJobs", "main"]


class MergeJobs(ResumeStep, BuildStep, SyncStep, GateStep, VerifyStep):
    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m taskmanager.engine.merge")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run a landing or sync job to its end or next stop")
    run.add_argument("job_id")
    run.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    # `finally` blocks run only if the SIGTERM of an expired lease ends the process as an exit.

    def terminate(signum: int, _frame: object) -> None:
        stop_waiting()
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    landing = MergeJobs.open(args.root.resolve())
    try:
        print(landing.run(args.job_id))
    finally:
        landing.claims.close()
    return 0
