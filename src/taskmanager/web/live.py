"""`LiveHub`: one estate document per app, one `Session` per `/ws` socket, diffed against what
that socket was last sent. `refresh()` is the whole detect-build-broadcast cycle, called on a timer
in `app.py` and directly by tests: the document is built off the session lock, which is held only
to swap it in, diff and send."""

import asyncio
import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from fastapi import WebSocketDisconnect
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Lease, Node
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import StateSchemaTooNew
from taskmanager.db.graph_reader import GraphData
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.db.utils import parse_db_datetime
from taskmanager.engine.archive import (
    ArchiveSchedule,
    archive_due,
    archive_path,
    archive_schedule,
    archived_repo,
)
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web import ui
from taskmanager.web.archived import Stores, archive_stores, bodies_with_archive, close_stores
from taskmanager.web.bodies import (
    BodyRepos,
    _condition_result,
    body_items,
    bulk_jobs,
    bulk_steps,
    job_body,
    lease_dict,
    refresh_relations,
)
from taskmanager.web.estate import build_estate
from taskmanager.web.events import (
    EventSource,
    EventType,
    Row,
    Window,
    event_view,
    in_window,
    read_events,
    window_events,
)

_MAX_WATCH: Final = 200
type WindowName = Literal["timeline", "item"]
_KINDS: Final = ("node", "run", "decision", "merge")
# Meta fields every build moves, so a build that changed nothing else sends no `meta` op.
_MOVING: Final = frozenset({"now", "hash"})

_logger = logging.getLogger(__name__)

ARCHIVE_RETRY = timedelta(minutes=1)
BUILD_RETRY = timedelta(seconds=5)


def _runtime_parts(
    repos: BodyRepos, data: GraphData, ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Lease, jobs, steps and conditions' cached results for `ids` -- the body parts a rev bump
    does not cover, since none of them live in the node's own row or in a table a rev trigger
    watches: the ledger records a step's end after the state write that bumped the rev. One
    bulk query each, regardless of how many ids are asked for."""
    jobs = bulk_jobs(repos.job_repo, ids)
    steps = bulk_steps(repos.node_repo, ids)
    cached_conditions = repos.cache.all_conditions(repos.condition_ttl)
    parts: dict[str, dict[str, Any]] = {}
    for node_id in ids:
        parts[node_id] = {
            "lease": lease_dict(data.leases.get(node_id)),
            "jobs": [job_body(j) for j in jobs.get(node_id, [])],
            "steps": steps.get(node_id, []),
            "conditions": [
                {
                    "idx": c.idx,
                    "needs": c.needs,
                    "command": c.command,
                    "stage": c.stage.value,
                    "last_result": _condition_result(cached_conditions, node_id, c),
                }
                for c in data.conditions.get(node_id, [])
            ],
        }
    return parts


def _next_deadline(
    leases: Mapping[str, Lease],
    cache_conn: sqlite3.Connection,
    condition_ttl: int,
    archive_boundary: datetime | None,
    now: datetime,
    reservation_expiry: datetime | None = None,
) -> datetime | None:
    """The earliest instant after `now` a display could flip on its own, with no write to
    trigger a rebuild: a live lease going stale, a cached condition result ageing out of its
    TTL, a completed spec crossing into the archive, or a reservation lapsing out of the timeline's
    first wave. An instant already past has flipped in
    the rebuild that asks, and the rows behind it (an expired result is never deleted) would
    otherwise keep the deadline in the past and rebuild on every tick."""
    deadlines = [d for d in (archive_boundary, reservation_expiry) if d is not None]
    deadlines += [
        lease.last_heartbeat + timedelta(seconds=lease.ttl_seconds)
        for lease in leases.values()
        if lease.ttl_seconds is not None
    ]
    rows = cache_conn.execute("SELECT checked_at FROM condition_results").fetchall()
    if rows:
        earliest_checked = min(parse_db_datetime(r[0]) for r in rows)
        deadlines.append(earliest_checked + timedelta(seconds=condition_ttl))
    return min((d for d in deadlines if d > now), default=None)


@dataclass(frozen=True)
class _Index:
    """A document's entities by id, the form a session's diff reads. Documents are never
    mutated once built, so a session holds the index it was last sent by reference."""

    node: Mapping[str, Any]
    run: Mapping[str, Any]
    decision: Mapping[str, Any]
    merge: Mapping[str, Any]
    meta: Mapping[str, Any]

    def entry(self, node_id: str) -> Any:
        return self.node.get(node_id) or self.decision.get(node_id)


_NOTHING: Final = _Index({}, {}, {}, {}, {})


def _index(document: Mapping[str, Any]) -> _Index:
    return _Index(
        document["nodes"],
        {r["id"]: r for r in document["runs"]},
        {d["id"]: d for d in document["decisions"]},
        {x["id"]: x for x in document["merges"]},
        {k: v for k, v in document["meta"].items() if k not in _MOVING},
    )


def _diff(sent: _Index, index: _Index, meta: Mapping[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for kind in _KINDS:
        old, new = getattr(sent, kind), getattr(index, kind)
        items += [{"op": kind, kind: v} for i, v in new.items() if old.get(i) != v]
        items += [{"op": "drop", "kind": kind, "id": i} for i in old if i not in new]
    if sent.meta != index.meta:
        items.append({"op": "meta", "meta": meta})
    return items


def _newest(source: EventSource) -> int:
    """The newest ledger id `source` holds. An archive id never reaches the hot ledger's own
    sequence, since every archived row was a hot row first, so every hot row written after this
    read has a larger id."""
    return max((int(r.event.id or 0) for r in source.rows), default=0)


class WindowFrame(BaseModel):
    from_: AwareDatetime | None = Field(default=None, alias="from")
    to: AwareDatetime | None = None
    node: str | None = None
    subtree: bool = False
    types: list[EventType] = Field(default_factory=list)
    specs: list[str] = Field(default_factory=list)

    def window(self) -> Window:
        return Window(
            self.from_,
            self.to,
            self.node,
            self.subtree,
            frozenset(self.types),
            frozenset(self.specs),
        )


class SubscribeFrame(BaseModel):
    id: int
    reset: bool = False
    watch: list[str] = Field(default_factory=list, max_length=_MAX_WATCH)
    windows: dict[WindowName, WindowFrame] = Field(default_factory=dict)


class Socket(Protocol):
    """What a session's transport needs to be: `LiveHub` never accepts, receives or closes
    it, so a real `WebSocket` and a test double are the same thing to it."""

    async def send_json(self, data: Any) -> None: ...


@dataclass(frozen=True)
class _Held:
    window: Window
    # The newest ledger id the window's read saw: a broadcast appends only rows past it.
    after: int


@dataclass
class Session:
    websocket: Socket
    watch: set[str] = field(default_factory=set)
    windows: dict[str, _Held] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # None until the first subscribe: a broadcast reaches only a socket that asked for the estate.
    sent: _Index | None = None
    sent_bodies: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Built:
    document: dict[str, Any]
    index: _Index
    bodies: dict[str, dict[str, Any]]
    source: EventSource
    fresh: list[tuple[Row, dict[str, Any]]]
    newest: int
    archive: int


class LiveHub:
    def __init__(
        self,
        snapshots: SnapshotBuilder,
        cache: CacheRepository,
        node_repo: NodeRepository,
        job_repo: JobRepository,
        assets_dir: Path,
        condition_ttl: Callable[[], int],
        state_db: Path,
        cache_db: Path,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
        stop: Callable[[], None] = lambda: None,
    ) -> None:
        self._stop = stop
        self._snapshots = snapshots
        self._cache = cache
        self._node_repo = node_repo
        self._job_repo = job_repo
        self._assets_dir = assets_dir
        self._condition_ttl = condition_ttl
        self._clock = clock
        self._state_db = state_db
        self._cache_db = cache_db
        # Dedicated connections that never write: a connection sees its own commits as no
        # change, so the ones a rebuild reads and writes through could never see the change
        # they exist to detect. `open` makes them, so a hub never opened holds no descriptor.
        self._watchers: tuple[sqlite3.Connection, ...] = ()
        self._ledger = LedgerRepository(node_repo.db)
        self._root = node_repo.db.taskmanager_dir.parent
        self._config = ConfigStore(self._root)
        self._last_versions: tuple[int, ...] | None = None
        self._deadline: datetime | None = None
        # ponytail: a spec due but blocked is tried again once a minute rather than on every
        # rebuild; reading its blockers' clearing from the change itself would make it immediate.
        self._archive_retry: datetime | None = None
        # A build that raised is tried again after BUILD_RETRY, not on every tick: a failure that
        # persists would otherwise rebuild the whole estate four times a second.
        self._build_retry: datetime | None = None
        # The archive's stores are opened again only when archive.db changes.
        self._archive_conn: sqlite3.Connection | None = None
        self._cold_stores: tuple[int, Stores] | None = None
        # A build thread and a subscribe thread both call `_cold`, and one may still be reading
        # the stores another replaces, so a replaced pair is closed only a generation later.
        self._cold_lock = threading.Lock()
        self._retired: Stores | None = None
        # Guards the swap, the diff and the send against a subscribe answered meanwhile: both
        # read and write a session's `sent*` fields, and a subscribe must always start from
        # what was last actually sent.
        self._lock = asyncio.Lock()
        # `self.sessions` is read from the threads `asyncio.to_thread` runs builds on, while a
        # socket connecting or closing mutates it from the event loop thread.
        self._sessions_lock = threading.Lock()
        self.sessions: dict[int, Session] = {}
        self.document: dict[str, Any] | None = None
        self._index = _NOTHING
        # The newest ledger id the swapped-in document's build saw.
        self._newest: int | None = None
        self._archive_seen: int | None = None
        self._bodies: dict[str, dict[str, Any]] = {}
        self._running: asyncio.Future[_Built] | None = None

    def open(self) -> None:
        # The ledger records a completion after the state write commits, so a rebuild that
        # state's change started may read the ledger before the completion lands in it.
        self._watchers = tuple(
            sqlite3.connect(str(path), check_same_thread=False)
            for path in (self._state_db, self._cache_db, self._node_repo.db.ledger_db)
        )

    def close(self) -> None:
        """Closes the watchers, the archive connection and every cold store the hub holds."""
        watchers, self._watchers = self._watchers, ()
        for conn in watchers:
            conn.close()
        archive_conn, self._archive_conn = self._archive_conn, None
        if archive_conn is not None:
            archive_conn.close()
        cold, self._cold_stores = self._cold_stores, None
        retired, self._retired = self._retired, None
        for stores in (cold[1] if cold is not None else None, retired):
            if stores is not None:
                close_stores(stores)

    def _body_repos(self) -> BodyRepos:
        return BodyRepos(
            node_repo=self._node_repo,
            job_repo=self._job_repo,
            cache=self._cache,
            condition_ttl=self._condition_ttl(),
            assets_dir=self._assets_dir,
        )

    @staticmethod
    def _archive_failed(spec_id: str, exc: Exception) -> None:
        _logger.warning("spec %s was not archived: %s", spec_id, type(exc).__name__)

    def _cold(self) -> Stores:
        with self._cold_lock:
            version = self._archive_version()
            if self._cold_stores is None or self._cold_stores[0] != version:
                stores = archive_stores(
                    self._root, self._cache, self._condition_ttl(), self._assets_dir
                )
                if self._retired is not None:
                    close_stores(self._retired)
                self._retired = self._cold_stores[1] if self._cold_stores is not None else None
                self._cold_stores = (version, stores)
            return self._cold_stores[1]

    def _hash(self) -> str:
        assert self.document is not None
        return str(self.document["meta"]["hash"])

    def open_session(self, websocket: Socket) -> Session:
        session = Session(websocket=websocket)
        with self._sessions_lock:
            self.sessions[id(session)] = session
        return session

    def close_session(self, session: Session) -> None:
        with self._sessions_lock:
            self.sessions.pop(id(session), None)

    def _watched(self) -> set[str]:
        with self._sessions_lock:
            return {i for session in self.sessions.values() for i in session.watch}

    async def _send(self, session: Session, message: dict[str, Any]) -> None:
        async with session.send_lock:
            try:
                await session.websocket.send_json(message)
            except WebSocketDisconnect, RuntimeError, OSError:
                pass

    async def handle_frame(self, session: Session, text: str) -> None:
        # Off the event loop, as a build is: a newly watched body and a changed window read the
        # databases. Under the lock, so the reads land between two swaps and the next
        # broadcast diffs from exactly what this answer carried.
        async with self._lock:
            message = await asyncio.to_thread(self._process_frame, session, text)
            await self._send(session, message)

    def _ensure_bodies(self, ids: Iterable[str]) -> None:
        """A session that starts watching an id must see its body right away, not once some
        unrelated write next triggers a rebuild -- on an idle estate that rebuild may never
        come."""
        wanted = [i for i in dict.fromkeys(ids) if i not in self._bodies]
        if not wanted:
            return
        view = DisplayView(self._snapshots, self._cache, self._condition_ttl())
        self._bodies.update(bodies_with_archive(view, self._body_repos(), wanted, self._cold))

    def _process_frame(self, session: Session, text: str) -> dict[str, Any]:
        # Every answer, an error included, names the build that sent it, so a page served by
        # another build reloads instead of applying a frame it cannot read.
        return {**self._answer_frame(session, text), "bundle": ui.bundle_hash()}

    def _answer_frame(self, session: Session, text: str) -> dict[str, Any]:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return {"type": "error", "re": None, "detail": "invalid JSON"}
        req_id = raw.get("id") if isinstance(raw, dict) else None
        req_id = req_id if isinstance(req_id, int) and not isinstance(req_id, bool) else None
        if not isinstance(raw, dict) or raw.get("type") != "subscribe":
            return {"type": "error", "re": req_id, "detail": "unknown frame type"}
        try:
            frame = SubscribeFrame.model_validate(raw)
        except ValidationError as exc:
            return {"type": "error", "re": req_id, "detail": str(exc)}
        if self.document is None:
            return {"type": "error", "re": frame.id, "detail": "the estate is not built yet"}
        try:
            return self._answer(session, frame)
        except StateSchemaTooNew as exc:
            _logger.error("subscribe %s: %s", frame.id, exc)
            self._stop()
            return {"type": "error", "re": frame.id, "detail": str(exc)}
        except Exception:
            # An uncaught error drops the socket, and the client reconnects with the same frame.
            _logger.exception("subscribe %s could not be answered", frame.id)
            return {
                "type": "error",
                "re": frame.id,
                "detail": "the server failed to answer the subscribe",
            }

    def _answer(self, session: Session, frame: SubscribeFrame) -> dict[str, Any]:
        session.watch = set(frame.watch)
        self._ensure_bodies(session.watch)
        wanted = {name: w.window() for name, w in frame.windows.items()}
        held = session.windows
        read = {
            name: w
            for name, w in wanted.items()
            if frame.reset or name not in held or held[name].window != w
        }
        windows: dict[str, dict[str, Any]] = {}
        newest = 0
        if read:
            source = read_events((self._hot_view(), self._body_repos()), self._cold())
            newest = _newest(source)
            windows = {name: window_events(w, source) for name, w in read.items()}
        session.windows = {
            name: _Held(w, newest) if name in read else held[name] for name, w in wanted.items()
        }

        if frame.reset:
            bodies = {i: self._bodies[i] for i in session.watch if i in self._bodies}
            session.sent = self._index
            session.sent_bodies = dict(bodies)
            return {
                "type": "snapshot",
                "re": frame.id,
                "hash": self._hash(),
                "estate": self.document,
                "windows": windows,
                "bodies": bodies,
            }
        items = self._entity_items(session)
        items += [{"op": "window", "name": name, **found} for name, found in windows.items()]
        items += self._body_items(session)
        return {"type": "update", "re": frame.id, "hash": self._hash(), "items": items}

    def _entity_items(self, session: Session) -> list[dict[str, Any]]:
        assert self.document is not None
        items = _diff(session.sent or _NOTHING, self._index, self.document["meta"])
        session.sent = self._index
        return items

    @staticmethod
    def _event_items(session: Session, built: _Built) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for row, view in built.fresh:
            names = [
                name
                for name, held in session.windows.items()
                if held.window.to is None
                and int(row.event.id or 0) > held.after
                and in_window(row, held.window, built.source)
            ]
            if names:
                items.append({"op": "event", "names": names, "event": view})
        return items

    def _body_items(self, session: Session) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for node_id in session.watch:
            new_body = self._bodies.get(node_id)
            if new_body is None:
                continue
            items.extend(body_items(node_id, session.sent_bodies.get(node_id), new_body))
            session.sent_bodies[node_id] = new_body
        for node_id in list(session.sent_bodies):
            if node_id not in session.watch:
                del session.sent_bodies[node_id]
        return items

    async def settle(self) -> None:
        """Returns once a build a cancelled refresh left on its thread has finished, so the
        connections it opens are closed with the rest."""
        running, self._running = self._running, None
        if running is not None:
            await asyncio.wait([running])

    async def refresh(self) -> None:
        if not self._should_rebuild():
            return
        try:
            # Shielded so a cancelled tick leaves the build running on its thread, where `settle`
            # can wait for it.
            self._running = asyncio.ensure_future(asyncio.to_thread(self._build, self._watched()))
            built = await asyncio.shield(self._running)
        except Exception as exc:
            # The change that failed must still read as unseen once the retry is due.
            self._last_versions = None
            if isinstance(exc, StateSchemaTooNew):
                _logger.error("estate build failed: %s", exc)
                self._stop()
            if self.document is None:
                # Nothing to serve: the app's startup refuses, as on a schema it cannot read.
                raise
            self._build_retry = self._clock() + BUILD_RETRY
            _logger.warning("estate build failed: %r", exc, exc_info=exc)
            return
        # Sent under the lock: a subscribe answered after this diff must not reach a client
        # before the broadcast whose diff it was computed against.
        async with self._lock:
            rekeyed = self._archive_seen != built.archive
            self._swap(built)
            with self._sessions_lock:
                sessions = [s for s in self.sessions.values() if s.sent is not None]
            for session in sessions:
                items = self._entity_items(session)
                items += self._event_items(session, built)
                items += self._rekeyed_items(session, built) if rekeyed else []
                items += self._body_items(session)
                if items:
                    await self._send(
                        session,
                        {
                            "type": "update",
                            "re": None,
                            "hash": self._hash(),
                            "bundle": ui.bundle_hash(),
                            "items": items,
                        },
                    )

    def _rekeyed_items(self, session: Session, built: _Built) -> list[dict[str, Any]]:
        """An archive write re-keys events from `h` to `a` ids and appends no hot row, so every
        window is read again."""
        session.windows = {n: _Held(h.window, built.newest) for n, h in session.windows.items()}
        return [
            {"op": "window", "name": name, **window_events(held.window, built.source)}
            for name, held in session.windows.items()
        ]

    def _swap(self, built: _Built) -> None:
        self.document = built.document
        self._index = built.index
        self._newest = built.newest
        self._archive_seen = built.archive
        # A subscribe answered while the build ran may watch ids the build never saw.
        watched = self._watched()
        bodies = {**self._bodies, **built.bodies}
        self._bodies = {i: b for i, b in bodies.items() if i in watched}

    def _should_rebuild(self) -> bool:
        if self._build_retry is not None and self._clock() < self._build_retry:
            return False
        versions = tuple(
            conn.execute("PRAGMA data_version").fetchone()[0] for conn in self._watchers
        )
        # The width keys come from config.yaml, which no database version moves.
        versions += self._config_stamp()
        changed = versions != self._last_versions
        due = self._deadline is not None and self._clock() >= self._deadline
        if not changed and not due:
            return False
        self._last_versions = versions
        return True

    def _config_stamp(self) -> tuple[int, ...]:
        try:
            stat = self._config.path.stat()
        except FileNotFoundError:
            return (0, 0)
        return (stat.st_mtime_ns, stat.st_size)

    def _archive_version(self) -> int:
        """Moves when another connection commits to archive.db, as the other databases' versions
        do; opening the file reads leave it unchanged."""
        if self._archive_conn is None:
            archived_repo(self._root).db.close()
            self._archive_conn = sqlite3.connect(
                str(archive_path(self._root)), check_same_thread=False
            )
        return int(self._archive_conn.execute("PRAGMA data_version").fetchone()[0])

    def _hot_view(self) -> DisplayView:
        return DisplayView(self._snapshots, self._cache, self._condition_ttl())

    def _schedule(self, view: DisplayView, now: datetime) -> ArchiveSchedule:
        specs: list[Node] = [
            node for node in view.snapshot.graph_data().nodes.values() if node.kind == NodeKind.SPEC
        ]
        hours = self._config.project().archive.automatically_after_hours
        return archive_schedule(specs, self._ledger, now, hours)

    def _build(self, watched: set[str]) -> _Built:
        now = self._clock()
        view = self._hot_view()
        schedule = self._schedule(view, now)
        if schedule.due and (self._archive_retry is None or now >= self._archive_retry):
            archive_due(self._root, now, self._archive_failed)
            view = self._hot_view()
            schedule = self._schedule(view, now)
            self._archive_retry = now + ARCHIVE_RETRY if schedule.due else None
        data = view.snapshot.graph_data()
        next_boundary = schedule.next_boundary
        if schedule.due and self._archive_retry is not None:
            next_boundary = min(filter(None, (next_boundary, self._archive_retry)))
        repos = self._body_repos()
        stores, cold = (view, repos), self._cold()
        assert self._cold_stores is not None
        archive = self._cold_stores[0]
        document = build_estate(stores, cold, now)
        index = _index(document)
        source = read_events(stores, cold)
        newest = _newest(source)
        fresh = (
            []
            if self._newest is None
            else [
                (row, event_view(row, source.records))
                for row in source.rows
                if row.store == "h" and int(row.event.id or 0) > self._newest
            ]
        )

        prior = dict(self._bodies)
        bodies = dict(prior)
        # A watched id with no body yet was set by a subscribe answering while this build ran.
        changed = [i for i in watched if i not in prior or self._index.entry(i) != index.entry(i)]
        bodies.update(bodies_with_archive(view, repos, changed, self._cold))
        # What no entry of the node's own holds -- a neighbour's status, its lease, the steps the
        # ledger records after the state write -- is read again for every hot body. An archived
        # body never moves.
        hot = {i: bodies[i] for i in watched if i in data.nodes}
        relations = refresh_relations(view, data, hot)
        for node_id, parts in _runtime_parts(repos, data, list(hot)).items():
            bodies[node_id] = {**bodies[node_id], **parts, **relations.get(node_id, {})}

        self._deadline = _next_deadline(
            data.leases,
            self._watchers[1],
            self._condition_ttl(),
            next_boundary,
            now,
            RuntimeRepository(repos.node_repo.db).next_reservation_expiry(now),
        )
        return _Built(document, index, bodies, source, fresh, newest, archive)
