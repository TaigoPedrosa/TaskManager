"""A lease written straight into the runtime store, for tests that need a held step without a
claim's node transition."""

from taskmanager.core.lockscope import Holder
from taskmanager.core.models import FileLock, Lease
from taskmanager.db.runtime_repo import (
    _INSERT_LEASE,
    RuntimeRepository,
    _conflicting,
    _insert_locks,
    _lease_row,
)


def take_lease(repo: RuntimeRepository, lease: Lease, locks: list[FileLock]) -> dict[str, Holder]:
    """`lease` written with `locks` in place of the rows it held, refused with the holders when
    another task's row conflicts."""
    with repo.db.spec_transaction() as conn:
        held = _conflicting(conn, locks, lease.task_id)
        if held:
            return held
        conn.execute(
            f"""
            {_INSERT_LEASE}
            ON CONFLICT(task_id) DO UPDATE SET
                agent_id=excluded.agent_id,
                session_id=excluded.session_id,
                account_id=excluded.account_id,
                worktree_path=excluded.worktree_path,
                branch_name=excluded.branch_name,
                last_heartbeat=excluded.last_heartbeat,
                ttl_seconds=excluded.ttl_seconds,
                action=excluded.action,
                review_hash=excluded.review_hash,
                model=excluded.model,
                token=excluded.token,
                investigate_hash=excluded.investigate_hash,
                claim_ready_at=excluded.claim_ready_at;
            """,
            _lease_row(lease),
        )
        conn.execute("DELETE FROM file_locks WHERE task_id = ?", (lease.task_id,))
        _insert_locks(conn, locks)
    return {}
