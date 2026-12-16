"""FastAPI application for the TaskManager interactive web visualizer."""

import asyncio
import base64
import copy
import hashlib
import ipaddress
import json
import logging
import mimetypes
import os
import re
import signal
import subprocess
import tempfile
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from dishka import make_container
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from taskmanager.core.enums import NodeKind, TransferMode, VerificationType
from taskmanager.core.models import LedgerEvent, Node
from taskmanager.core.status import (
    ConditionStage,
    DecisionEffect,
    DecisionStatus,
    Outcome,
    Status,
)
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager, StateSchemaTooNew
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import TaskManagerProvider
from taskmanager.engine.assets import ASSET_NAME_RE
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ConfigError, ConfigStore, project_name
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.operations import OperationError, Operations
from taskmanager.engine.operations.config import set_config, unset_config, web_editable
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder, stored_status
from taskmanager.web.archived import ColdStores, Stores, archive_stores
from taskmanager.web.bodies import BodyRepos, attachments_with_size, build_bodies
from taskmanager.web.estate import EstateError, build_estate
from taskmanager.web.events import EventType, Window, event_view, events_in, read_events
from taskmanager.web.live import LiveHub
from taskmanager.web.settings import settings_document
from taskmanager.web.ui import get_web_html

# The page's own paths, read by main.js's router: /<view>, with ?item=<id> and ?tab=<tab>.
# item_page redirects an older /<view>/<id> link to /<view>?item=<id>.
PAGE_VIEWS = frozenset({"now", "decisions", "specs", "map", "stats", "timeline"})

# The page's third-party scripts, pinned copies served at /vendor and embedded in an export.
VENDOR_DIR = Path(__file__).with_name("static") / "vendor"


class SpecCreate(BaseModel):
    title: str
    slug: str | None = None
    priority: int = 50
    review: bool = True
    fix: bool = True
    merge_on: str | None = None


# `merge_on` is written as given and refused by the write's own check, which allows it on a spec
# only, so a plan or a non-spec update naming it gets that rule's message, not a silent drop.
# `merge` is a plain string in every body below, so a refused value reaches `parse_merge` and its
# message rather than a schema error.
class PlanCreate(BaseModel):
    title: str
    spec: str
    slug: str | None = None
    priority: int = 50
    order: int = 0
    review: bool | None = None
    fix: bool | None = None
    merge: str | None = None
    merge_on: str | None = None


class TaskCreate(BaseModel):
    title: str
    plan: str
    slug: str | None = None
    priority: int = 50
    order: int = 0
    depends_on: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    review: bool | None = None
    fix: bool | None = None
    merge: str | None = None
    requires: list[str] = Field(default_factory=list)
    frontmatter: dict[str, Any] = Field(default_factory=dict)


class NodeUpdate(BaseModel):
    title: str | None = None
    priority: int | None = None
    acceptable_models: list[str] | None = None
    target_repo: str | None = None
    frontmatter_set: dict[str, Any] | None = None
    frontmatter_unset: list[str] | None = None
    review: bool | None = None
    fix: bool | None = None
    merge: str | None = None
    requires: list[str] | None = None
    merge_order: list[str] | None = None
    merge_on: str | None = None


class NoteRequest(BaseModel):
    note: str


class ReopenRequest(NoteRequest):
    new_branch: bool = False


class ResetRequest(NoteRequest):
    to: Status
    outcome: Outcome | None = None


class ConditionCreate(BaseModel):
    needs: str
    command: str
    stage: ConditionStage = ConditionStage.CLAIM


class DependencyAdd(BaseModel):
    id: str


class DependenciesUpdate(BaseModel):
    add: list[DependencyAdd] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class SupersedeRequest(BaseModel):
    by: str
    transfer_blocks: str | list[str] = TransferMode.ALL.value


class MoveRequest(BaseModel):
    plan: str


class ConfigWrite(BaseModel):
    value: str


class SectionWrite(BaseModel):
    content: str
    header: str | None = None


class VerificationCreate(BaseModel):
    type: VerificationType
    target_path: str
    expected_pattern: str | None = None


class DecisionOptionIn(BaseModel):
    key: str
    label: str
    description: str = ""
    effect: DecisionEffect = DecisionEffect.NONE


class DecisionCreate(BaseModel):
    question: str
    slug: str | None = None
    priority: int = 50
    context: str | None = None
    options: list[DecisionOptionIn] = Field(default_factory=list)
    recommend: str | None = None
    allow_custom: bool = True
    raised_by: str | None = None
    blocks: list[str] = Field(default_factory=list)


class DecisionAnswerRequest(BaseModel):
    option: str | None = None
    text: str = ""
    rationale: str = ""


class DecisionWithdrawRequest(BaseModel):
    reason: str = ""


class DecisionBlocksUpdate(BaseModel):
    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class AttachmentCreate(BaseModel):
    filename: str
    content_base64: str
    caption: str = ""
    source: str | None = None


def _is_ip_address(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _host_pin(host: str, port: int) -> Callable[[str], bool]:
    """Admits a `Host` header that names the bound port and either an IP address or the name the
    server is bound to (`localhost` included). Under DNS rebinding, an attacker's page navigates
    to a hostname that resolves to this machine but is still spelled with the attacker's own
    domain -- the browser then sends that domain in *both* `Host` and `Origin`, so comparing the
    two never catches it. No rebinding can spell an IP address, so every address is admitted: a
    wildcard `--expose` bind serves a client that reaches the machine by any of its addresses,
    IPv6 ones in brackets included."""
    names = {host.lower(), "localhost"}

    def admits(header: str) -> bool:
        try:
            url = urlsplit(f"//{header}")
            port_matches = url.port == port
        except ValueError:
            return False
        name = url.hostname or ""
        return port_matches and (name in names or _is_ip_address(name))

    return admits


class _SameOriginOnly:
    """Wraps every route, `/ws` included: a read leaks the estate as surely as a write changes
    it. A refused socket is closed before it is accepted, so it never receives a frame."""

    def __init__(self, app: ASGIApp, admits_host: Callable[[str], bool] | None) -> None:
        self._app = app
        self._admits_host = admits_host

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        checked = scope["type"] in ("http", "websocket")
        refusal = self._refusal(Headers(scope=scope)) if checked else None
        if refusal is None:
            await self._app(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": refusal})
        else:
            await JSONResponse({"detail": refusal}, status_code=403)(scope, receive, send)

    def _refusal(self, headers: Headers) -> str | None:
        host = headers.get("host", "")
        if self._admits_host is not None and not self._admits_host(host):
            return "unrecognized Host"
        origin = headers.get("origin")
        if origin is not None and urlsplit(origin).netloc != host:
            return "cross-origin request refused"
        return None


def _git_user_name(project_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(project_root), "config", "user.name"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _write_guard(default_actor: str) -> Any:
    def guard(request: Request) -> str:
        """Every mutating route depends on this: a JSON body forces a CORS preflight a foreign
        page cannot pass, on top of the Host and Origin checks `_SameOriginOnly` runs first."""
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(403, "write requires Content-Type: application/json")
        return request.headers.get("x-tm-actor") or default_actor

    return guard


@contextmanager
def _refusals() -> Iterator[None]:
    try:
        yield
    except OperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


_logger = logging.getLogger(__name__)

# Header values are latin-1 on the wire: anything outside printable ASCII, a quote or a
# backslash cannot sit inside the quoted `filename=` form; `filename*` carries the real name.
_ASCII_UNSAFE = re.compile(r'[^\x20-\x7e]|["\\]')

_MIN_PAGE_LIMIT = 1
_MAX_PAGE_LIMIT = 200
_DEFAULT_DECISIONS_LIMIT = 50


def _parse_page_limit(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        limit = int(raw)
    except ValueError as exc:
        raise HTTPException(400, "limit must be an integer") from exc
    if not (_MIN_PAGE_LIMIT <= limit <= _MAX_PAGE_LIMIT):
        raise HTTPException(400, f"limit is {_MIN_PAGE_LIMIT}..{_MAX_PAGE_LIMIT}")
    return limit


def _node_details(
    ids: list[str],
    view: DisplayView,
    repos: BodyRepos,
    cold: Callable[[], Stores] | None = None,
) -> dict[str, dict[str, Any]]:
    """An id the hot estate lacks is read from the archive, which `cold` opens."""
    details = _hot_details(ids, view, repos)
    if cold is not None and (missing := [i for i in ids if i not in details]):
        details |= _hot_details(missing, *cold())
    return details


def _hot_details(ids: list[str], view: DisplayView, repos: BodyRepos) -> dict[str, dict[str, Any]]:
    bodies = build_bodies(view, ids, repos=repos)
    return {
        node_id: {
            **body,
            "dependencies": repos.node_repo.get_dependencies(node_id),
            "blocked_by": repos.node_repo.get_blocked_by(node_id),
        }
        for node_id, body in bodies.items()
    }


def _encode_decisions_cursor(created_at: str, node_id: str, query_hash: str) -> str:
    payload = json.dumps({"c": created_at, "i": node_id, "q": query_hash})
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def _decode_decisions_cursor(raw: str) -> tuple[datetime, str, str]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        return datetime.fromisoformat(payload["c"]), str(payload["i"]), str(payload["q"])
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(400, "invalid cursor") from exc


def paginate_decisions(
    decisions: list[Node], *, status: str | None, cursor: str | None, limit: int
) -> tuple[list[Node], str | None]:
    """Newest first (`created_at` desc, then `id` desc), keyset-paged by a cursor bound to the query."""
    ordered = sorted(decisions, key=lambda d: (d.created_at, d.id), reverse=True)
    query_hash = hashlib.sha256(
        json.dumps({"status": status}, sort_keys=True).encode("utf-8")
    ).hexdigest()

    start = 0
    if cursor is not None:
        c_created, c_id, c_hash = _decode_decisions_cursor(cursor)
        if c_hash != query_hash:
            raise HTTPException(400, "cursor is for a different query")
        start = next(
            (idx for idx, d in enumerate(ordered) if (d.created_at, d.id) < (c_created, c_id)),
            len(ordered),
        )

    page = ordered[start : start + limit]
    next_cursor = None
    if start + limit < len(ordered):
        last = page[-1]
        next_cursor = _encode_decisions_cursor(last.created_at.isoformat(), last.id, query_hash)
    return page, next_cursor


def _closed_at(node: Node, status: Status | DecisionStatus) -> datetime:
    """When an answered or withdrawn decision closed; a close recorded without its time reads
    the node's last write."""
    data = read_decision(node)
    if status == DecisionStatus.ANSWERED and data.answer is not None:
        return data.answer.answered_at
    return data.withdrawn_at or node.updated_at


def _decision_item(node: Node, node_repo: NodeRepository, assets_dir: Path) -> dict[str, Any]:
    status = stored_status(node)
    item: dict[str, Any] = {
        "id": node.id,
        "title": node.title,
        "status": status.value,
        "priority": node.priority,
        "created_at": node.created_at.isoformat(),
        "decision": node.frontmatter.get("decision") or {},
        "attachments": attachments_with_size(assets_dir, node.frontmatter.get("attachments") or []),
    }
    # A closed row reads its closing age and the nodes it was blocking; an open row reads neither.
    if status != DecisionStatus.OPEN:
        item["closed_at"] = _closed_at(node, status).isoformat()
        item["was_blocking"] = len(node_repo.get_blocked_by(node.id))
    return item


# The tasks a decision cannot be made to block: finished, or set aside for good.
_NOT_ADDABLE = frozenset({Status.DONE, Status.ABANDONED, Status.SUPERSEDED})


def _sigterm_self() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def create_app(
    project_root: Path,
    host: str = "127.0.0.1",
    port: int | None = None,
    stop: Callable[[], None] = _sigterm_self,
) -> FastAPI:
    # `port=None` (in-process tests) skips Host pinning and keeps only the Origin-must-equal-Host
    # check; `tm web` always passes the port it bound.
    admits_host = _host_pin(host, port) if port is not None else None
    Actor = Annotated[str, Depends(_write_guard(_git_user_name(project_root) or "web"))]
    db_dir = project_root / ".taskmanager"
    assets_dir = db_dir / "assets"
    container = make_container(TaskManagerProvider(project_root))
    db_mgr = container.get(DatabaseManager)
    node_repo = container.get(NodeRepository)
    operations = container.get(Operations).with_actor("web")
    snapshots = container.get(SnapshotBuilder)
    # A verb or a lease release may start or stop a landing, so the claims carry the engine.
    claims = MergeJobs.open(project_root).claims

    def claims_as(actor: str) -> Claims:
        scoped = copy.copy(claims)
        scoped.ops = claims.ops.with_actor(actor)
        return scoped

    jobs = container.get(JobRepository)
    ledger = container.get(LedgerRepository)
    cache = container.get(CacheRepository)

    def _condition_ttl() -> int:
        return ConfigStore(project_root).project().condition_ttl

    live_hub = LiveHub(
        snapshots=snapshots,
        cache=cache,
        node_repo=node_repo,
        job_repo=jobs,
        assets_dir=assets_dir,
        condition_ttl=_condition_ttl,
        state_db=db_mgr.state_db,
        cache_db=db_mgr.cache_db,
        stop=stop,
    )

    async def live_loop() -> None:
        while True:
            try:
                await asyncio.sleep(0.25)
                await live_hub.refresh()
            except asyncio.CancelledError:
                break
            except Exception:
                # One failed rebuild (a locked database, a half-written row) must not end live
                # updates for every client until the server restarts; the next tick retries.
                _logger.exception("live refresh failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        live_hub.open()
        try:
            await live_hub.refresh()
            watcher_task = asyncio.create_task(live_loop())
            try:
                yield
            finally:
                watcher_task.cancel()
                try:
                    await watcher_task
                except asyncio.CancelledError:
                    pass
                await live_hub.settle()
        finally:
            live_hub.close()
            claims.close()
            container.close()

    # No /docs or /redoc: both pages load unpinned scripts from a CDN into this origin.
    app = FastAPI(title="TaskManager Visualizer", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(_SameOriginOnly, admits_host=admits_host)

    @app.exception_handler(StateSchemaTooNew)
    async def schema_moved(request: Request, exc: StateSchemaTooNew) -> JSONResponse:
        _logger.error("%s %s: %s", request.method, request.url.path, exc)
        stop()
        return JSONResponse({"detail": str(exc)}, status_code=503)

    def new_view() -> DisplayView:
        """One snapshot per request, so every display in one response reads the same tree."""
        return DisplayView(snapshots, cache, _condition_ttl())

    def cold_stores() -> Iterator[ColdStores]:
        """The archive's stores of one request, opened on first use and closed once it is
        answered."""
        cold = ColdStores(lambda: archive_stores(project_root, cache, _condition_ttl(), assets_dir))
        try:
            yield cold
        finally:
            cold.close()

    Cold = Annotated[ColdStores, Depends(cold_stores)]

    def _body_repos() -> BodyRepos:
        return BodyRepos(
            node_repo=node_repo,
            job_repo=jobs,
            cache=cache,
            condition_ttl=_condition_ttl(),
            assets_dir=assets_dir,
        )

    def hot_stores() -> Stores:
        return new_view(), _body_repos()

    def _window_time(raw: str | None, name: str) -> datetime | None:
        if not raw:
            return None
        try:
            at = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise HTTPException(400, f"{name} is not an ISO 8601 time: {raw}") from exc
        return at if at.tzinfo else at.replace(tzinfo=UTC)

    @app.get("/api/estate")
    def get_estate(cold: Cold) -> dict[str, Any]:
        try:
            return build_estate(hot_stores(), cold(), datetime.now(tz=UTC))
        except EstateError as exc:
            raise HTTPException(500, str(exc)) from exc

    @app.get("/api/config")
    def get_config() -> dict[str, Any]:
        try:
            return settings_document(project_root)
        except ConfigError as exc:
            raise HTTPException(400, str(exc)) from exc

    def write_config(key: str, actor: str, value: str | None) -> dict[str, str]:
        store = ConfigStore(
            project_root,
            lambda before, after: operations.check_default_branches(before, after),
        )

        def record(command: str, payload: dict[str, Any]) -> None:
            ledger.append(
                LedgerEvent(actor_id=actor, command=command, target_id="config", payload=payload)
            )

        try:
            if not web_editable(key, store.stored()):
                raise HTTPException(403, f"{key} is not written from the browser")
            with _refusals():
                if value is None:
                    unset_config(store, key, record)
                else:
                    set_config(store, key, value, record)
        except ConfigError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"key": key}

    @app.put("/api/config/{key:path}")
    def put_config(key: str, body: ConfigWrite, actor: Actor) -> dict[str, str]:
        return write_config(key, actor, body.value)

    @app.delete("/api/config/{key:path}")
    def delete_config(key: str, actor: Actor) -> dict[str, str]:
        return write_config(key, actor, None)

    @app.get("/api/events")
    def get_events(
        cold: Cold,
        id: str | None = None,
        from_: Annotated[str | None, Query(alias="from")] = None,
        to: str | None = None,
        node: str | None = None,
        subtree: bool = False,
        types: str | None = None,
        specs: str | None = None,
    ) -> dict[str, Any]:
        if id is not None:
            source = read_events(hot_stores(), cold())
            row = next((r for r in source.rows if r.id == id), None)
            if row is None:
                raise HTTPException(404, "Event not found")
            return event_view(row, source.records)
        try:
            kinds = frozenset(EventType(t) for t in types.split(",") if t) if types else frozenset()
        except ValueError as exc:
            raise HTTPException(400, f"types: {exc}") from exc
        window = Window(
            _window_time(from_, "from"),
            _window_time(to, "to"),
            node or None,
            subtree,
            kinds,
            frozenset(t for t in specs.split(",") if t) if specs else frozenset(),
        )
        return events_in(window, hot_stores(), cold())

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        session = live_hub.open_session(websocket)
        try:
            while True:
                text = await websocket.receive_text()
                await live_hub.handle_frame(session, text)
        except WebSocketDisconnect:
            pass
        finally:
            live_hub.close_session(session)

    # `:path` on this and the decision routes: a stored decision id can hold a `/` from its
    # repository's path, and the decision pane reads its detail here.
    @app.get("/api/nodes/{node_id:path}")
    def get_node_detail(node_id: str, cold: Cold) -> dict[str, Any]:
        view = new_view()
        detail = _node_details([node_id], view, _body_repos(), cold).get(node_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Node not found")
        return detail

    _DECISION_TAB_STATUS = {
        "open": DecisionStatus.OPEN,
        "answered": DecisionStatus.ANSWERED,
        "withdrawn": DecisionStatus.WITHDRAWN,
    }

    @app.post("/api/specs", status_code=201)
    def create_spec(body: SpecCreate, actor: Actor) -> dict[str, str]:
        with _refusals():
            spec_id = operations.with_actor(actor).add_spec(
                body.title,
                body.slug,
                body.priority,
                review=body.review,
                fix=body.fix,
                merge_on=body.merge_on,
            )
        return {"id": spec_id}

    @app.post("/api/plans", status_code=201)
    def create_plan(body: PlanCreate, actor: Actor) -> dict[str, Any]:
        with _refusals():
            plan_id = operations.with_actor(actor).add_plan(
                body.title,
                body.spec,
                body.slug,
                body.priority,
                body.order,
                review=body.review,
                fix=body.fix,
                merge=body.merge,
                merge_on=body.merge_on,
            )
        return {"id": plan_id}

    @app.post("/api/tasks", status_code=201)
    def create_task(body: TaskCreate, actor: Actor) -> dict[str, str]:
        with _refusals():
            task_id = operations.with_actor(actor).add_task(
                body.title,
                body.plan,
                body.slug,
                body.priority,
                body.order,
                body.depends_on,
                body.models,
                review=body.review,
                fix=body.fix,
                merge=body.merge,
                requires=body.requires,
                frontmatter=body.frontmatter,
            )
        return {"id": task_id}

    @app.patch("/api/nodes/{node_id}")
    def patch_node(node_id: str, body: NodeUpdate, actor: Actor) -> dict[str, Any]:
        frontmatter_set = body.frontmatter_set
        if body.merge_on is not None:
            frontmatter_set = {**(frontmatter_set or {}), "merge_on": body.merge_on}
        with _refusals():
            changed = operations.with_actor(actor).update_node(
                node_id,
                title=body.title,
                priority=body.priority,
                models=body.acceptable_models,
                repo=body.target_repo,
                frontmatter_set=frontmatter_set,
                frontmatter_unset=body.frontmatter_unset,
                review=body.review,
                fix=body.fix,
                merge=body.merge,
                requires=body.requires,
                merge_order=body.merge_order,
            )
        return changed

    @app.post("/api/nodes/{node_id}/dependencies")
    def post_dependencies(
        node_id: str, body: DependenciesUpdate, actor: Actor
    ) -> list[dict[str, Any]]:
        with _refusals():
            deps = operations.with_actor(actor).set_dependencies(
                node_id, [d.id for d in body.add], body.remove
            )
        return [{"id": dep_id} for dep_id in deps]

    @app.post("/api/nodes/{node_id}/supersede")
    def post_supersede(node_id: str, body: SupersedeRequest, actor: Actor) -> dict[str, str]:
        transfer = (
            body.transfer_blocks
            if isinstance(body.transfer_blocks, str)
            else ",".join(body.transfer_blocks)
        )
        with _refusals():
            operations.with_actor(actor).supersede(node_id, body.by, transfer)
        return {"superseded_by": body.by}

    @app.post("/api/nodes/{node_id}/move")
    def post_move(node_id: str, body: MoveRequest, actor: Actor) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).move_task(node_id, body.plan)
        return {"plan": body.plan}

    @app.put("/api/nodes/{node_id}/sections/{key}")
    def put_section(node_id: str, key: str, body: SectionWrite, actor: Actor) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).set_section(node_id, key, body.content, body.header)
        return {"key": key}

    @app.delete("/api/nodes/{node_id}/sections/{key}")
    def delete_section(node_id: str, key: str, actor: Actor) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).remove_section(node_id, key)
        return {"key": key}

    @app.post("/api/nodes/{node_id}/verifications", status_code=201)
    def post_verification(node_id: str, body: VerificationCreate, actor: Actor) -> dict[str, Any]:
        with _refusals():
            ver = operations.with_actor(actor).add_verification(
                node_id, body.type, body.target_path, body.expected_pattern
            )
        return {
            "id": ver.id,
            "type": ver.verification_type.value,
            "target": ver.target_path,
            "pattern": ver.expected_pattern,
        }

    @app.delete("/api/nodes/{node_id}/verifications/{verification_id}")
    def delete_verification(node_id: str, verification_id: int, actor: Actor) -> dict[str, int]:
        with _refusals():
            operations.with_actor(actor).remove_verification(node_id, verification_id)
        return {"id": verification_id}

    @app.post("/api/nodes/{node_id}/verify")
    def post_verify(node_id: str, actor: Actor) -> list[dict[str, Any]]:
        with _refusals():
            _all_passed, results = operations.with_actor(actor).run_verifications(node_id)
        return [
            {
                "id": r.verification_id,
                "type": r.verification_type.value,
                "target": r.target_path,
                "passed": r.passed,
                "detail": r.message,
            }
            for r in results
        ]

    def _moved(node_id: str) -> dict[str, str]:
        node = node_repo.get_node(node_id)
        return {"id": node_id, "status": node.status.value if node else ""}

    @app.post("/api/nodes/{node_id}/reopen")
    def post_reopen(node_id: str, body: ReopenRequest, actor: Actor) -> dict[str, str]:
        with _refusals():
            claims_as(actor).reopen(node_id, body.note, new_branch=body.new_branch)
        return _moved(node_id)

    @app.post("/api/nodes/{node_id}/reset")
    def post_reset(node_id: str, body: ResetRequest, actor: Actor) -> dict[str, str]:
        with _refusals():
            claims_as(actor).reset(node_id, body.to, body.note, outcome=body.outcome)
        return _moved(node_id)

    @app.post("/api/nodes/{node_id}/defer")
    def post_defer(node_id: str, body: NoteRequest, actor: Actor) -> dict[str, str]:
        with _refusals():
            claims_as(actor).defer(node_id, body.note)
        return _moved(node_id)

    @app.post("/api/nodes/{node_id}/abandon")
    def post_abandon(node_id: str, body: NoteRequest, actor: Actor) -> dict[str, str]:
        with _refusals():
            claims_as(actor).abandon(node_id, body.note)
        return _moved(node_id)

    @app.post("/api/nodes/{node_id}/conditions", status_code=201)
    def post_condition(node_id: str, body: ConditionCreate, actor: Actor) -> dict[str, Any]:
        with _refusals():
            added = operations.with_actor(actor).add_condition(
                node_id, body.needs, body.command, body.stage
            )
        return added.model_dump(mode="json")

    @app.delete("/api/nodes/{node_id}/conditions/{idx}")
    def delete_condition(node_id: str, idx: int, actor: Actor) -> dict[str, int]:
        with _refusals():
            operations.with_actor(actor).remove_condition(node_id, idx)
        return {"idx": idx}

    @app.delete("/api/nodes/{node_id}/lease")
    def delete_lease(node_id: str, actor: Actor) -> dict[str, str]:
        with _refusals():
            claims = claims_as(actor)
            # The owner takes the step back from its holder: the claim it reads is the one it ends.
            lease = claims.runtime.get_lease(node_id)
            claims.release(node_id, token=lease.token if lease else None)
        return _moved(node_id)

    @app.post("/api/leases/sweep")
    def post_sweep(actor: Actor) -> dict[str, list[str]]:
        with _refusals():
            swept = claims_as(actor).sweep()
        return {"swept": swept}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, f"no job '{job_id}'")
        return job.model_dump(mode="json")

    @app.get("/api/decisions")
    def list_decisions(
        status: str | None = None, cursor: str | None = None, limit: str | None = None
    ) -> dict[str, Any]:
        page_limit = _parse_page_limit(limit, _DEFAULT_DECISIONS_LIMIT)
        decisions = node_repo.list_nodes(kind=NodeKind.DECISION)
        if status is not None:
            wanted = _DECISION_TAB_STATUS.get(status.lower())
            if wanted is None:
                raise HTTPException(400, "status is one of: open, answered, withdrawn")
            decisions = [d for d in decisions if stored_status(d) == wanted]
        page, next_cursor = paginate_decisions(
            decisions, status=status, cursor=cursor, limit=page_limit
        )
        by_status = node_repo.count_by_status(NodeKind.DECISION)
        counts = {
            tab: by_status.get(wanted.value, 0) for tab, wanted in _DECISION_TAB_STATUS.items()
        }
        return {
            "items": [_decision_item(d, node_repo, assets_dir) for d in page],
            "next": next_cursor,
            "counts": counts,
        }

    @app.post("/api/decisions", status_code=201)
    def create_decision(body: DecisionCreate, actor: Actor) -> dict[str, str]:
        # Operations.add_decision still takes the CLI's "key|Label|description|effect" strings;
        # the web form collects the same fields structured, so it is rejoined here rather than
        # growing a second option shape inside Operations.
        options = [f"{o.key}|{o.label}|{o.description}|{o.effect.value}" for o in body.options]
        with _refusals():
            decision_id = operations.with_actor(actor).add_decision(
                body.question,
                body.slug,
                body.priority,
                body.context,
                options,
                body.recommend,
                body.allow_custom,
                body.raised_by,
                body.blocks,
            )
        return {"id": decision_id}

    @app.post("/api/decisions/{decision_id:path}/answer")
    def post_decision_answer(
        decision_id: str, body: DecisionAnswerRequest, actor: Actor
    ) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).answer_decision(
                decision_id, body.option, body.text, body.rationale, actor
            )
        return {"id": decision_id}

    @app.post("/api/decisions/{decision_id:path}/reopen")
    def post_decision_reopen(decision_id: str, actor: Actor) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).reopen_decision(decision_id)
        return {"id": decision_id}

    @app.post("/api/decisions/{decision_id:path}/withdraw")
    def post_decision_withdraw(
        decision_id: str, body: DecisionWithdrawRequest, actor: Actor
    ) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).withdraw_decision(decision_id, body.reason)
        return {"id": decision_id}

    @app.get("/api/decisions/{decision_id:path}/candidates")
    def get_decision_candidates(decision_id: str) -> dict[str, Any]:
        """The tasks `+ Add task` offers: every task not already waiting on the decision and not
        finished or set aside, in id order."""
        decision = node_repo.get_node(decision_id)
        if decision is None or decision.kind != NodeKind.DECISION:
            raise HTTPException(404, f"no decision '{decision_id}'")
        waiting = set(node_repo.get_blocked_by(decision_id))
        tasks = [
            t
            for t in node_repo.list_nodes(kind=NodeKind.TASK)
            if t.id not in waiting and t.status not in _NOT_ADDABLE
        ]
        view = new_view()
        return {
            "items": [
                {"id": t.id, "title": t.title, "display": view.display(t)}
                for t in sorted(tasks, key=lambda t: t.id)
            ]
        }

    @app.post("/api/decisions/{decision_id:path}/blocks")
    def post_decision_blocks(
        decision_id: str, body: DecisionBlocksUpdate, actor: Actor
    ) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).link_decision(
                decision_id, add=body.add, remove=body.remove
            )
        return {"id": decision_id}

    # -- attachments (§4, §5) ----------------------------------------------------------------

    @app.post("/api/nodes/{node_id}/attachments", status_code=201)
    def post_attachment(node_id: str, body: AttachmentCreate, actor: Actor) -> dict[str, Any]:
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except ValueError as exc:
            raise HTTPException(400, "content_base64 is not valid base64") from exc
        # Basename only: a filename is never a path, so `../../etc/passwd` cannot escape the
        # temp directory it is written into before Operations.attach copies it by content hash.
        # `Path(name).name` passes "." and ".." through unchanged (pathlib does not treat them
        # as having no name component), and joining either back onto the temp dir resolves to
        # the dir itself, so `write_bytes` hit an uncaught IsADirectoryError -- a 500, not the
        # 400 a bad filename should be.
        filename = Path(body.filename).name or "attachment"
        if filename in (".", "..") or "\0" in filename or len(filename.encode()) > 255:
            raise HTTPException(400, "filename is not valid")
        with _refusals(), tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / filename
            tmp_path.write_bytes(content)
            entry = operations.with_actor(actor).attach(
                node_id, tmp_path, body.caption, body.source
            )
        return entry

    @app.post("/api/nodes/{node_id}/attachments/check")
    def post_attachment_check(node_id: str, actor: Actor) -> list[dict[str, Any]]:
        with _refusals():
            entries = operations.with_actor(actor).list_attachments(node_id, check=True)
        return entries

    @app.delete("/api/nodes/{node_id}/attachments/{asset}")
    def delete_attachment(node_id: str, asset: str, actor: Actor) -> dict[str, str]:
        with _refusals():
            operations.with_actor(actor).detach(node_id, asset)
        return {"asset": asset}

    # -- file serving (§4): read-only, no write guard ------------------------------------------

    def _served_headers(mime: str, filename: str) -> dict[str, str]:
        """A served file is same-origin content on the app that also runs `test_command`
        verifications, so anything that can render as a *document* here (an uploaded
        `evidence.html`, an SVG with an inline `<script>`) would execute with that origin's
        privileges if it is opened directly rather than embedded. `nosniff` stops the browser
        from upgrading a mislabelled file to something more active than its declared type;
        `sandbox` strips scripts, forms and top-level navigation from a direct open; and only a
        real image is offered `inline` -- everything else downloads, since `<img>`/`<video>`
        embedding ignores Content-Disposition but a direct navigation honours it."""
        disposition = "inline" if mime.startswith("image/") else "attachment"
        return {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Content-Disposition": (
                f'{disposition}; filename="{_ASCII_UNSAFE.sub("_", filename)}"; '
                f"filename*=UTF-8''{quote(filename, safe='')}"
            ),
        }

    @app.get("/assets/{name}")
    def get_asset(name: str) -> FileResponse:
        if not ASSET_NAME_RE.fullmatch(name):
            raise HTTPException(404, "not found")
        assets_dir = (db_dir / "assets").resolve()
        candidate = (assets_dir / name).resolve()
        if not candidate.is_relative_to(assets_dir) or not candidate.is_file():
            raise HTTPException(404, "not found")
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return FileResponse(candidate, headers=_served_headers(mime, name))

    @app.get("/api/file")
    def get_file(path: str) -> FileResponse:
        root = project_root.resolve()
        # `.resolve()` follows symlinks, so a symlink inside root that points outside it
        # still fails the is_relative_to check below -- the real path is what is checked,
        # not the requested one. An absolute `path` overriding the join the same way.
        try:
            candidate = (root / path).resolve()
        except (OSError, ValueError) as exc:
            raise HTTPException(404, "not found") from exc
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise HTTPException(404, "not found")
        mime = mimetypes.guess_type(candidate.name)[0] or ""
        if not mime.startswith("image/"):
            raise HTTPException(404, "not found")
        return FileResponse(candidate, headers=_served_headers(mime, candidate.name))

    app.mount("/vendor", StaticFiles(directory=VENDOR_DIR), name="vendor")

    # Registered last, so a view path never shadows /api, /assets, /vendor or /ws.
    @app.get("/", response_class=HTMLResponse)
    @app.get("/{view}", response_class=HTMLResponse)
    async def page(view: str = "now") -> HTMLResponse:
        if view not in PAGE_VIEWS:
            raise HTTPException(404, "Not Found")
        # A reload must fetch the build the server runs now, not a cached page.
        return HTMLResponse(
            get_web_html(project_name(project_root)), headers={"Cache-Control": "no-store"}
        )

    @app.get("/{view}/{node_id:path}")
    async def item_page(view: str, node_id: str) -> RedirectResponse:
        if view not in PAGE_VIEWS:
            raise HTTPException(404, "Not Found")
        return RedirectResponse(f"/{view}?item={quote(node_id, safe='')}")

    return app
