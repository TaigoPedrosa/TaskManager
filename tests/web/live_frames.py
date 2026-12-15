"""The `/ws` v2 frames the real `LiveHub` sends one session while the real CLI writes, and the
snapshot a fresh session gets afterwards, for `live_store.test.mjs` to replay through store.js.

    uv run python tests/web/live_frames.py

Each write is followed by one `refresh()`, so every update frame is one write's diff.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from dishka import Container, make_container
from seed_estate import Seed, base

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import TaskManagerProvider
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.web.live import LiveHub

TASK = "S1-P1-a"
WATCH = [TASK, "decision-pick"]
WINDOWS: dict[str, dict[str, Any]] = {"timeline": {}, "item": {"node": TASK}}


class Socket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


def subscribe(req_id: int, reset: bool, windows: dict[str, dict[str, Any]]) -> str:
    frame = {"type": "subscribe", "id": req_id, "reset": reset, "watch": WATCH, "windows": windows}
    return json.dumps(frame)


async def frames(root: Path) -> dict[str, Any]:
    s = Seed(root)
    base(s)
    s.add("S1-P1", "a", "First task")
    s.add("S1-P1", "b", "Second task")
    container = make_container(TaskManagerProvider(root))
    node_repo = container.get(NodeRepository)
    hub = LiveHub(
        snapshots=container.get(SnapshotBuilder),
        cache=container.get(CacheRepository),
        node_repo=node_repo,
        job_repo=container.get(JobRepository),
        assets_dir=root / ".taskmanager" / "assets",
        condition_ttl=lambda: 300,
        state_db=node_repo.db.state_db,
        cache_db=node_repo.db.cache_db,
    )
    hub.open()
    try:
        return await recorded(s, hub, container, root)
    finally:
        hub.close()
        container.close()


async def recorded(s: Seed, hub: LiveHub, container: Container, root: Path) -> dict[str, Any]:
    await hub.refresh()
    socket = Socket()
    session = hub.open_session(socket)
    await hub.handle_frame(session, subscribe(1, True, WINDOWS))

    notes = root / "notes.md"
    notes.write_text("The totals sum every source.\n")
    writes = [
        ("task", "start", TASK, "--agent", "agent", "--session", "live"),
        ("section", "set", f"{TASK}:notes", "--file", str(notes)),
        ("section", "remove", f"{TASK}:notes"),
        (
            "decision",
            "add",
            "Which?",
            "--slug",
            "pick",
            "--option",
            "x|X|Ex",
            "--blocks",
            "S1-P1-b",
        ),
        ("decision", "answer", "decision-pick", "--option", "x"),
        ("spec", "add", "Second spec", "--slug", "S2"),
    ]
    for args in writes:
        if args[:2] == ("section", "set"):
            lease = container.get(RuntimeRepository).get_lease(TASK)
            assert lease is not None
            args = (*args, "--token", lease.token)
        s.tm(*args)
        await hub.refresh()
    await hub.handle_frame(session, subscribe(2, False, {**WINDOWS, "item": {"node": "S1"}}))

    fresh = Socket()
    await hub.handle_frame(
        hub.open_session(fresh), subscribe(1, True, {**WINDOWS, "item": {"node": "S1"}})
    )
    expected = fresh.sent[-1]
    return {"frames": socket.sent, "expected": expected, "filters": await filtered(hub, expected)}


async def filtered(hub: LiveHub, expected: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """`[window, the server's answer for it]` for each bound a window can set, so a static
    export's client-side filter is held to the server's."""
    events = expected["windows"]["timeline"]["events"]
    mid = events[len(events) // 2]
    filters: list[dict[str, Any]] = [
        {"from": mid["t"]},
        {"to": mid["t"]},
        {"node": TASK},
        {"node": "S1"},
        {"node": "S1", "subtree": True},
        {"types": [mid["type"]]},
        {"specs": ["S1"]},
        {"specs": ["S2"]},
        {"types": []},
        {"specs": []},
    ]
    answers: list[list[dict[str, Any]]] = []
    for i in range(0, len(filters), 2):
        windows = dict(zip(("timeline", "item"), filters[i : i + 2], strict=False))
        socket = Socket()
        await hub.handle_frame(hub.open_session(socket), subscribe(1, True, windows))
        answers += [[w, socket.sent[-1]["windows"][n]] for n, w in windows.items()]
    return answers


def main() -> None:
    for key, value in {"NAME": "Seed", "EMAIL": "seed@example.com"}.items():
        os.environ.setdefault(f"GIT_AUTHOR_{key}", value)
        os.environ.setdefault(f"GIT_COMMITTER_{key}", value)
    root = Path(tempfile.mkdtemp(prefix="tm-live-"))
    try:
        json.dump(asyncio.run(frames(root)), sys.stdout)
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
