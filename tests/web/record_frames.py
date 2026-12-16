"""The `/ws` v2 frames the real `LiveHub` sends one session across the `full` seed's CLI writes,
one at a time, and the snapshot a fresh session gets afterwards, for `store_seam.test.mjs` to
replay through store.js, `archive_due` included: it re-keys events from `h` to `a`.

    uv run python tests/web/record_frames.py

The session subscribes with every window before the first write and each write is followed by one
`refresh()`, so every update frame is one write's diff.
"""

import asyncio
import json
import os
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dishka import Container, make_container
from seed_estate import LEASE_SECONDS, Seed, building, full, scratch
from typer.testing import Result

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import TaskManagerProvider
from taskmanager.engine.archive import archive_due
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.web.live import LiveHub, Session

PLAN = "S1-P1"
TASKS = [
    f"{PLAN}-{slug}"
    for slug in [
        "held",
        "landed",
        "implementing",
        "reviewing",
        "fixing",
        "merging",
        "failing",
        "queued",
        "blocked",
        "waiting",
        "ready",
    ]
]
WATCH = [
    "S1",
    PLAN,
    *TASKS,
    "OLD",
    "OLD-P",
    "OLD-P-t",
    "decision-keep",
    "decision-date",
    "decision-round",
]
WINDOWS: dict[str, dict[str, Any]] = {
    "timeline": {},
    "item": {"node": f"{PLAN}-landed"},
}


class Socket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


class Recorder(Seed):
    """A `Seed` that opens the hub and its session once `tm init` has made the estate, and
    refreshes the hub after every CLI write."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.loop = asyncio.new_event_loop()
        self.socket = Socket()
        self.hub: LiveHub | None = None
        self.container: Container | None = None
        self.session: Session | None = None
        # How far the hub's clock runs ahead of the wall clock the CLI writes with.
        self.ahead = timedelta()

    def tm(self, *args: str, code: int = 0) -> Result:
        res = super().tm(*args, code=code)
        if self.hub is None:
            self.open_hub()
        else:
            self.refresh()
        return res

    def open_hub(self) -> None:
        self.container = container = make_container(TaskManagerProvider(self.root))
        node_repo = container.get(NodeRepository)
        self.hub = LiveHub(
            snapshots=container.get(SnapshotBuilder),
            cache=container.get(CacheRepository),
            node_repo=node_repo,
            job_repo=container.get(JobRepository),
            assets_dir=self.root / ".taskmanager" / "assets",
            condition_ttl=lambda: 300,
            state_db=node_repo.db.state_db,
            cache_db=node_repo.db.cache_db,
            clock=lambda: datetime.now(tz=UTC) + self.ahead,
        )
        self.hub.open()
        self.refresh()
        self.session = self.hub.open_session(self.socket)
        self.loop.run_until_complete(self.hub.handle_frame(self.session, subscribe(1)))

    def close(self) -> None:
        self.loop.close()
        if self.hub is not None:
            self.hub.close()
        if self.container is not None:
            self.container.close()

    def refresh(self) -> None:
        assert self.hub is not None
        self.loop.run_until_complete(self.hub.refresh())


def subscribe(req_id: int) -> str:
    frame = {"type": "subscribe", "id": req_id, "reset": True, "watch": WATCH, "windows": WINDOWS}
    return json.dumps(frame)


def record(root: Path) -> dict[str, Any]:
    with building():
        return recorded(root)


def recorded(root: Path) -> dict[str, Any]:
    s = Recorder(root)
    try:
        return replay(s)
    finally:
        s.close()


def replay(s: Recorder) -> dict[str, Any]:
    full(s)
    archive_due(s.root, datetime.now(tz=UTC) + timedelta(days=30))
    s.refresh()
    s.tm("config", "set", "lease_ttl", str(LEASE_SECONDS))
    s.tm("task", "heartbeat", f"{PLAN}-implementing")
    # The lease lapses with no database write: the hub's own deadline rebuilds the estate.
    s.ahead = timedelta(seconds=LEASE_SECONDS + 1)
    s.refresh()
    assert s.hub is not None
    fresh = Socket()
    s.loop.run_until_complete(s.hub.handle_frame(s.hub.open_session(fresh), subscribe(1)))
    return {
        "watch": WATCH,
        "windows": WINDOWS,
        "frames": s.socket.sent,
        "expected": fresh.sent[-1],
    }


def main() -> None:
    for key, value in {"NAME": "Seed", "EMAIL": "seed@example.com"}.items():
        os.environ.setdefault(f"GIT_AUTHOR_{key}", value)
        os.environ.setdefault(f"GIT_COMMITTER_{key}", value)
    root = scratch()
    try:
        json.dump(record(root), sys.stdout)
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
