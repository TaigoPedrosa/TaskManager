import subprocess
from datetime import UTC, datetime


def to_db_timestamp(val: datetime | None = None) -> str:
    if val is None:
        return datetime.now(tz=UTC).isoformat()
    if val.tzinfo is None:
        return val.astimezone(UTC).isoformat()
    return val.astimezone(UTC).isoformat()


def parse_db_datetime(val: str | datetime) -> datetime:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.astimezone(UTC)
        return val.astimezone(UTC)
    dt = datetime.fromisoformat(val.strip())
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def lease_alive(ttl: int | None, last_heartbeat: datetime, now: datetime) -> bool:
    # A null TTL is a landing job stopped for an agent: its lease holds until the agent resumes.
    return ttl is None or (now - last_heartbeat).total_seconds() <= ttl


# A migration asks while it holds the estate's write lock, so a `ps` stuck on /proc cannot hold
# it for longer than this.
PS_TIMEOUT_SECONDS = 5

# The modules whose `run <job>` is a detached job runner: a merge or sync, and a step's command.
# `engine.landing` is the merge runner's name before the rename, still running in an upgraded estate.
JOB_RUNNERS = (
    "taskmanager.engine.merge",
    "taskmanager.engine.landing",
    "taskmanager.engine.command",
)


def job_process_alive(job_id: str, pid: int) -> bool:
    """Whether `pid` still runs job `job_id`'s detached runner, of any `JOB_RUNNERS`. Matched on
    the command line, since a pid recorded long ago may name an unrelated process by now. Raises
    `OSError` when `ps` cannot run or does not answer within `PS_TIMEOUT_SECONDS`, `TimeoutError`
    for the latter."""
    try:
        command = subprocess.run(
            ["ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=PS_TIMEOUT_SECONDS,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"ps -p {pid} did not answer within {PS_TIMEOUT_SECONDS} s") from exc
    return any(f"{runner} run {job_id}" in command for runner in JOB_RUNNERS)
