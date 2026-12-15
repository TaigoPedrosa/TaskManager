"""Integration tests for the TaskManager web visualizer and CLI commands."""

import base64
import json
import re
import shutil
import socket
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.commands.web import _find_available_port
from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType, VerificationType
from taskmanager.core.lockscope import lock_domain
from taskmanager.core.models import (
    FileLock,
    Lease,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
)
from taskmanager.core.status import Action, DecisionStatus, Outcome, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository, locked_key
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.web.app import create_app
from taskmanager.web.static_export import export_static_html

runner = CliRunner()

_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def test_web_api_endpoints_and_ui(estate: Path) -> None:
    node_repo = NodeRepository(closed_with_test(DatabaseManager(estate / ".taskmanager")))

    # Add sample spec, plan, task
    node_repo.save_node(Node(id="AUTH", kind=NodeKind.SPEC, title="Authentication Spec"))
    node_repo.save_node(Node(id="AUTH-P1", kind=NodeKind.PLAN, title="JWT Auth Plan"))
    node_repo.save_node(
        Node(
            id="AUTH-T1",
            kind=NodeKind.TASK,
            title="Implement Token Verification",
            status=Status.READY,
            priority=85,
            acceptable_models=["claude-3-7-sonnet"],
        )
    )
    node_repo.save_section(
        NodeSection(
            node_id="AUTH-T1",
            section_key="steps",
            ordinal=1,
            header="## Steps",
            content="- [ ] Step 1: Write test",
        )
    )
    node_repo.add_verification(
        NodeVerification(
            node_id="AUTH-T1",
            verification_type=VerificationType.FILE_EXISTS,
            target_path="src/auth/jwt.py",
        )
    )

    with TestClient(create_app(estate)) as client:
        # 1. Index HTML
        res_index = client.get("/")
        assert res_index.status_code == 200
        assert f"<title>{estate.name}</title>" in res_index.text

        # 2. /api/estate
        body = client.get("/api/estate").json()
        assert {"AUTH", "AUTH-T1"} <= set(body["nodes"])

        # 4. /api/nodes/{id}
        res_node = client.get("/api/nodes/AUTH-T1")
        assert res_node.status_code == 200
        node_detail = res_node.json()
        assert node_detail["node"]["id"] == "AUTH-T1"
        assert node_detail["node"]["priority"] == 85
        assert node_detail["display"] == "READY"
        assert len(node_detail["sections"]) == 1
        assert node_detail["sections"][0]["header"] == "## Steps"
        assert len(node_detail["verifications"]) == 1

        # 5. /api/nodes/nonexistent -> 404
        res_404 = client.get("/api/nodes/NONEXISTENT")
        assert res_404.status_code == 404

        # 6. WebSocket connection
        with client.websocket_connect("/ws") as ws:
            # Connection established successfully
            assert ws is not None


def test_static_html_export(estate: Path) -> None:
    node_repo = NodeRepository(closed_with_test(DatabaseManager(estate / ".taskmanager")))
    node_repo.save_node(Node(id="AUTH", kind=NodeKind.SPEC, title="Auth Spec"))

    out_file = estate / "dashboard.html"
    result_path = export_static_html(estate, out_file)
    assert result_path.exists()
    content = result_path.read_text(encoding="utf-8")
    assert "window.STATIC_DATA" in content
    assert "AUTH" in content


def test_static_export_embeds_a_sections_own_markdown_image(estate: Path) -> None:
    # ![capture](evidence/x.png) renders client-side from the raw markdown (marked.parse), so
    # a relative path resolves against nothing once the file is opened from anywhere but the
    # exact export location -- the static export has no server left to serve it either.
    node_repo = NodeRepository(closed_with_test(DatabaseManager(estate / ".taskmanager")))
    node_repo.save_node(Node(id="AUTH", kind=NodeKind.SPEC, title="Auth Spec"))
    (estate / "evidence").mkdir()
    (estate / "evidence" / "x.png").write_bytes(_PNG_1PX)
    node_repo.save_section(
        NodeSection(
            node_id="AUTH",
            section_key="evidence",
            ordinal=1,
            header="## Evidence",
            content="![capture](evidence/x.png)",
        )
    )

    out_file = estate / "dashboard.html"
    content = export_static_html(estate, out_file).read_text(encoding="utf-8")

    # The section's own content is what tree.js/detail.js render as markdown client side.
    static_match = re.search(r"window.STATIC_DATA = (\{.*?\});</script>", content)
    assert static_match
    static_data = json.loads(static_match.group(1))
    section = static_data["bodies"]["AUTH"]["sections"][0]
    assert (
        section["content"]
        == "![capture](data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=)"
    )


def test_find_available_port() -> None:
    port = _find_available_port("127.0.0.1", 6701)
    assert isinstance(port, int)
    assert port >= 6701


def _time_wait_port() -> int:
    """A port whose only holder is a TIME-WAIT connection: the accepting side closes first."""
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = int(listener.getsockname()[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            accepted, _ = listener.accept()
            accepted.close()
            client.recv(1)
    return port


def _listener(family: socket.AddressFamily, address: tuple[Any, ...]) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    if family == socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    sock.bind(address)
    sock.listen()
    return sock


def test_find_available_port_takes_a_port_only_time_wait_holds() -> None:
    port = _time_wait_port()
    assert _find_available_port("127.0.0.1", port) == port


def test_find_available_port_skips_a_port_a_listener_holds() -> None:
    with _listener(socket.AF_INET, ("127.0.0.1", 0)) as held:
        port = int(held.getsockname()[1])
        assert _find_available_port("127.0.0.1", port) > port


def test_find_available_port_skips_a_port_busy_on_any_address_of_localhost() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    infos = socket.getaddrinfo(
        "localhost", port, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE
    )
    assert infos
    for family, _kind, _proto, _canon, address in infos:
        try:
            held = _listener(family, address)
        except OSError:
            continue
        with held:
            assert _find_available_port("localhost", port) > port


def test_find_available_port_takes_the_ipv6_wildcard_beside_an_ipv4_listener() -> None:
    with _listener(socket.AF_INET, ("0.0.0.0", 0)) as held:
        port = int(held.getsockname()[1])
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as v6:
                v6.bind(("::", 0))
        except OSError:
            pytest.skip("the kernel cannot bind ::")
        assert _find_available_port("::", port) == port


def test_find_available_port_without_reuse_address_refuses_a_time_wait_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _time_wait_port()
    monkeypatch.setattr(sys, "platform", "cygwin")
    assert _find_available_port("127.0.0.1", port) > port


def test_find_available_port_refuses_a_host_it_cannot_resolve_or_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unresolvable(*_args: Any) -> list[Any]:
        raise socket.gaierror("no such host")

    monkeypatch.setattr(socket, "getaddrinfo", unresolvable)
    with pytest.raises(RuntimeError, match="Could not find an available port"):
        _find_available_port("nowhere.invalid", 6701, max_attempts=2)

    def unopenable(*_args: Any) -> list[Any]:
        return [(socket.AF_UNIX, socket.SOCK_STREAM, 0, "", ("x", 0))]

    def refuse(*_args: Any, **_kw: Any) -> socket.socket:
        raise OSError("family not supported")

    monkeypatch.setattr(socket, "getaddrinfo", unopenable)
    monkeypatch.setattr(socket, "socket", refuse)
    with pytest.raises(RuntimeError, match="Could not find an available port"):
        _find_available_port("nowhere.invalid", 6701, max_attempts=2)


def test_cli_web_export_command(estate: Path) -> None:
    out_file = estate / "exported.html"
    res_export = runner.invoke(app, ["web", "export", "-o", str(out_file), "--path", str(estate)])
    assert res_export.exit_code == 0
    assert "Exported static HTML visualizer" in res_export.stdout
    assert out_file.exists()


def test_cli_web_uninitialized_error(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_proj"
    empty_dir.mkdir()
    res = runner.invoke(app, ["web", "export", "--path", str(empty_dir)])
    assert res.exit_code != 0
    assert "not initialized" in res.stderr


SEEDED_DISPLAY = {
    "T-READY": "READY",
    "T-IMPLEMENTING": "IMPLEMENTING",
    "T-STALE": "STALE",
    "T-WAITING-REVIEW": "WAITING_REVIEW",
    "T-WAITING-FIX": "WAITING_FIX",
    "T-WAITING-MERGE": "WAITING_MERGE",
    "T-COMPLETED": "COMPLETED",
    "T-FAILED": "FAILED",
    "T-DEFERRED": "DEFERRED",
    "T-ABANDONED": "ABANDONED",
    "T-SUPERSEDED": "SUPERSEDED",
    "T-AWAITING-DECISION": "AWAITING_DECISION",
    "T-BLOCKED": "BLOCKED_BY_TASK",
    "T-BLOCKED-BY-LEASE": "BLOCKED_BY_LEASE",
}


@pytest.fixture(scope="module")
def every_display_project(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("display") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    db_mgr = DatabaseManager(root / ".taskmanager")
    node_repo = NodeRepository(db_mgr)
    for node_id, kind in (("SPEC", NodeKind.SPEC), ("PLAN", NodeKind.PLAN)):
        node_repo.save_node(
            Node(
                id=node_id,
                kind=kind,
                title=node_id.title(),
                status=Status.READY,
                review=False,
                fix=False,
            )
        )
    node_repo.add_relation(
        NodeRelation(source_id="SPEC", target_id="PLAN", relation_type=RelationType.CONTAINS)
    )
    shared_path = "src/shared/module.py"
    leased_only_path = "src/shared/leased_only.py"

    def add_task(task_id: str, status: Status, repo: str = "core", **fields: Any) -> None:
        node_repo.save_node(
            Node(
                id=task_id,
                kind=NodeKind.TASK,
                title=f"Task {task_id}",
                status=status,
                review=True,
                fix=True,
                target_repo=repo,
                acceptable_models=["claude-opus-5"] if repo == "core" else ["gemini-flash"],
                **fields,
            )
        )
        node_repo.add_relation(
            NodeRelation(source_id="PLAN", target_id=task_id, relation_type=RelationType.CONTAINS)
        )

    add_task("T-READY", Status.READY)
    add_task(
        "T-IMPLEMENTING", Status.READY, repo="web", frontmatter={"declared_files": [shared_path]}
    )
    add_task("T-STALE", Status.IMPLEMENTING, claimed_from=Status.READY)
    add_task("T-WAITING-REVIEW", Status.IMPLEMENTED)
    add_task("T-WAITING-FIX", Status.REVIEWED, outcome=Outcome.REJECT)
    add_task("T-WAITING-MERGE", Status.REVIEWED, outcome=Outcome.APPROVE)
    add_task("T-COMPLETED", Status.COMPLETED)
    add_task("T-FAILED", Status.FAILED)
    add_task("T-DEFERRED", Status.DEFERRED)
    add_task("T-ABANDONED", Status.ABANDONED)
    add_task("T-SUPERSEDED", Status.SUPERSEDED)
    add_task("T-AWAITING-DECISION", Status.READY)
    add_task("T-BLOCKED", Status.READY)
    add_task(
        "T-BLOCKED-BY-LEASE",
        Status.REVIEWED,
        repo="web",
        outcome=Outcome.REJECT,
        frontmatter={"declared_files": [leased_only_path]},
    )
    node_repo.save_node(
        Node(id="DECISION", kind=NodeKind.DECISION, title="Which way?", status=DecisionStatus.OPEN)
    )
    for source, target in (
        ("T-AWAITING-DECISION", "DECISION"),
        ("T-BLOCKED", "T-IMPLEMENTING"),
        ("T-BLOCKED", "T-SUPERSEDED"),
    ):
        node_repo.add_relation(
            NodeRelation(source_id=source, target_id=target, relation_type=RelationType.DEPENDS_ON)
        )
    node_repo.save_section(
        NodeSection(
            node_id="T-DEFERRED",
            section_key="deferral",
            ordinal=1,
            header="## Deferral",
            content="line one\nline two",
        )
    )
    claimed = node_repo.get_node("T-IMPLEMENTING")
    assert claimed is not None
    claimed.status, claimed.claimed_from = Status.IMPLEMENTING, Status.READY
    lease = Lease(
        task_id="T-IMPLEMENTING",
        agent_id="agent",
        session_id="session",
        branch_name="tm/T-IMPLEMENTING",
        action=Action.IMPLEMENT,
        acquired_at=datetime.now(tz=UTC),
        last_heartbeat=datetime.now(tz=UTC),
        ttl_seconds=86400,
    )
    runtime = RuntimeRepository(db_mgr)
    snapshot = SnapshotBuilder(node_repo, runtime, JobRepository(db_mgr)).build()
    domain = lock_domain(snapshot, "T-IMPLEMENTING", Action.IMPLEMENT)
    assert runtime.claim(
        lease,
        [
            FileLock(domain=domain, file_path=locked_key("web", path), task_id="T-IMPLEMENTING")
            for path in (shared_path, leased_only_path)
        ],
        claimed,
    )
    _add_container_graphs(node_repo)
    db_mgr.close()
    return root


@pytest.fixture(scope="module")
def client(every_display_project: Path) -> Iterator[TestClient]:
    with TestClient(create_app(every_display_project)) as shared:
        yield shared


def _add_container_graphs(node_repo: NodeRepository) -> None:
    node_repo.save_node(Node(id="S", kind=NodeKind.SPEC, title="Spec", status=Status.READY))
    node_repo.save_node(Node(id="S-P1", kind=NodeKind.PLAN, title="Plan", status=Status.READY))
    node_repo.add_relation(
        NodeRelation(source_id="S", target_id="S-P1", relation_type=RelationType.CONTAINS)
    )
    node_repo.save_node(
        Node(id="S-P1-T1", kind=NodeKind.TASK, title="Task", status=Status.COMPLETED)
    )
    node_repo.add_relation(
        NodeRelation(source_id="S-P1", target_id="S-P1-T1", relation_type=RelationType.CONTAINS)
    )
    # A DB can hold specs and, separately, plans with no spec parent at all: both must reach the
    # root, not just whichever an `if specs / else` split happened to pick.
    node_repo.save_node(Node(id="ROOT-SPEC", kind=NodeKind.SPEC, title="Spec"))
    node_repo.save_node(Node(id="ROOT-SPEC-PLAN", kind=NodeKind.PLAN, title="Spec-parented plan"))
    node_repo.save_node(Node(id="STANDALONE-PLAN", kind=NodeKind.PLAN, title="Standalone plan"))
    node_repo.save_node(Node(id="STANDALONE-TASK", kind=NodeKind.TASK, title="Standalone task"))
    node_repo.add_relation(
        NodeRelation(
            source_id="ROOT-SPEC", target_id="ROOT-SPEC-PLAN", relation_type=RelationType.CONTAINS
        )
    )
    node_repo.add_relation(
        NodeRelation(
            source_id="STANDALONE-PLAN",
            target_id="STANDALONE-TASK",
            relation_type=RelationType.CONTAINS,
        )
    )
    # The page shows Open/Answered/Withdrawn for a decision dependency rather than the stored
    # NOT_STARTED/COMPLETED/ABANDONED, so the detail carries the dependency's own kind.
    node_repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="Task"))
    node_repo.save_node(
        Node(
            id="decision-D1", kind=NodeKind.DECISION, title="Which way?", status=DecisionStatus.OPEN
        )
    )
    node_repo.add_relation(
        NodeRelation(source_id="T1", target_id="decision-D1", relation_type=RelationType.DEPENDS_ON)
    )


def test_a_plan_reads_the_display_of_its_started_descendant(client: TestClient) -> None:
    plan = client.get("/api/nodes/PLAN").json()
    # Nothing re-derived the stored rollup, so the display reads the started descendant.
    assert (plan["node"]["status"], plan["display"]) == ("READY", "IMPLEMENTING")


@pytest.mark.parametrize(("task_id", "display"), sorted(SEEDED_DISPLAY.items()))
def test_every_seeded_task_reads_its_display_status(
    client: TestClient, task_id: str, display: str
) -> None:
    assert client.get(f"/api/nodes/{task_id}").json()["display"] == display


def test_a_container_shows_its_stored_status_beside_its_display(client: TestClient) -> None:
    spec = client.get("/api/nodes/S").json()
    # Nothing re-derived the stored rollup, so the display reads the started descendant.
    assert (spec["node"]["status"], spec["display"]) == ("READY", "IMPLEMENTING")


def test_standalone_plans_and_a_specs_children_all_reach_the_root(client: TestClient) -> None:
    nodes = client.get("/api/estate").json()["nodes"]
    assert {i for i, n in nodes.items() if n["parent"] is None} >= {"STANDALONE-PLAN", "ROOT-SPEC"}
    assert nodes["STANDALONE-PLAN"]["children"] == ["STANDALONE-TASK"]
    assert nodes["ROOT-SPEC"]["children"] == ["ROOT-SPEC-PLAN"]


def test_a_task_body_carries_its_dependents(client: TestClient) -> None:
    assert client.get("/api/nodes/T-BLOCKED").json()["dependent_details"] == []
    implementing = client.get("/api/nodes/T-IMPLEMENTING").json()
    assert [d["id"] for d in implementing["dependent_details"]] == ["T-BLOCKED"]


def test_a_task_lists_its_dependencies_with_their_own_status(client: TestClient) -> None:
    blocked = client.get("/api/nodes/T-BLOCKED").json()

    assert blocked["display"] == "BLOCKED_BY_TASK"
    assert blocked["dependency_details"] == [
        {
            "id": "T-IMPLEMENTING",
            "title": "Task T-IMPLEMENTING",
            "kind": "task",
            "status": "IMPLEMENTING",
            "finished": False,
            "stage": "claim",
        },
        {
            "id": "T-SUPERSEDED",
            "title": "Task T-SUPERSEDED",
            "kind": "task",
            "status": "SUPERSEDED",
            "finished": True,
            "stage": "claim",
        },
    ]
    assert [d["id"] for d in blocked["dependency_details"] if not d["finished"]] == [
        "T-IMPLEMENTING"
    ]


def test_dependency_details_carry_kind_so_the_page_can_tell_a_decision_apart(
    client: TestClient,
) -> None:
    assert client.get("/api/nodes/T1").json()["dependency_details"] == [
        {
            "id": "decision-D1",
            "title": "Which way?",
            "kind": "decision",
            "status": "OPEN",
            "finished": False,
            "stage": "claim",
        }
    ]


def test_node_detail_lists_every_section(client: TestClient) -> None:
    deferred = client.get("/api/nodes/T-DEFERRED").json()

    assert deferred["display"] == "DEFERRED"
    assert deferred["sections"][0]["content"] == "line one\nline two"


def test_node_bodies_carry_repo_and_models_for_filtering(client: TestClient) -> None:
    completed = client.get("/api/nodes/T-COMPLETED").json()
    implementing = client.get("/api/nodes/T-IMPLEMENTING").json()

    assert completed["node"]["target_repo"] == "core"
    assert completed["node"]["acceptable_models"] == ["claude-opus-5"]
    assert implementing["node"]["target_repo"] == "web"
    assert implementing["node"]["acceptable_models"] == ["gemini-flash"]
    assert implementing["display"] == "IMPLEMENTING"


def test_static_export_embeds_every_seeded_node_and_the_shell(
    every_display_project: Path, tmp_path: Path
) -> None:
    out = export_static_html(every_display_project, tmp_path / "out" / "all.html")
    html = out.read_text(encoding="utf-8")

    static_match = re.search(r"window.STATIC_DATA = (\{.*?\});</script>", html)
    assert static_match
    static = json.loads(static_match.group(1))
    assert set(SEEDED_DISPLAY) <= set(static["estate"]["nodes"])
    assert set(SEEDED_DISPLAY) <= set(static["bodies"])
    assert '<main id="main">' in html


def test_index_names_the_project_from_config(estate: Path) -> None:
    (estate / ".taskmanager" / "config.yaml").write_text("name: Billing\n", encoding="utf-8")

    with TestClient(create_app(estate)) as client:
        res = client.get("/")

    assert "<title>Billing</title>" in res.text
