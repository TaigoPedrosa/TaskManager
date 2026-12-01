"""Attachment embedding in the static export (§4): image attachments up to 2 MB ship as
`data:` URIs; larger or missing ones stay name-only links the page renders without a server."""

import json
import re
from pathlib import Path

from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node, NodeSection
from taskmanager.core.status import DecisionStatus
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.assets import store_asset
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web.archived import archive_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.events import MAX_EVENTS, Window, events_in
from taskmanager.web.static_export import export_static_html

_PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de000000174944415478da62fcffff3f0305050005000500a0e0d9670000"
    "0000000049454e44ae426082"
)


def _seed(root: Path) -> None:
    db_mgr = DatabaseManager(root / ".taskmanager")
    db_mgr.init_all()
    node_repo = NodeRepository(db_mgr)
    node_repo.save_node(Node(id="SPEC", kind=NodeKind.SPEC, title="Spec"))
    asset_name, mime = store_asset(root / ".taskmanager" / "assets", _write_source(root))
    node = node_repo.get_node("SPEC")
    assert node is not None
    node.frontmatter["attachments"] = [
        {"asset": asset_name, "name": "shot.png", "caption": "", "mime": mime, "source": {}}
    ]
    node_repo.save_node(node)


def _write_source(root: Path) -> Path:
    src = root / "shot.png"
    src.write_bytes(_PNG_1PX)
    return src


def test_small_image_attachment_embeds_as_data_uri(tmp_path: Path) -> None:
    _seed(tmp_path)
    out = export_static_html(tmp_path, tmp_path / "export.html")
    html = out.read_text(encoding="utf-8")
    assert "data:image/png;base64," in html


def test_a_decisions_image_attachment_embeds_in_the_estate_document(tmp_path: Path) -> None:
    db_mgr = DatabaseManager(tmp_path / ".taskmanager")
    db_mgr.init_all()
    asset_name, mime = store_asset(tmp_path / ".taskmanager" / "assets", _write_source(tmp_path))
    NodeRepository(db_mgr).save_node(
        Node(
            id="decision-pic",
            kind=NodeKind.DECISION,
            title="pic",
            status=DecisionStatus.OPEN,
            frontmatter={
                "attachments": [
                    {"asset": asset_name, "name": "shot.png", "mime": mime, "source": {}}
                ]
            },
        )
    )

    out = export_static_html(tmp_path, tmp_path / "export.html")
    data = _static_data(out.read_text(encoding="utf-8"))

    [decision] = data["estate"]["decisions"]
    assert decision["attachments"][0]["data_uri"].startswith("data:image/png;base64,")


def test_oversized_attachment_is_not_embedded(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import taskmanager.web.static_export as static_export_mod

    monkeypatch.setattr(static_export_mod, "_MAX_INLINE_ASSET_BYTES", 1)
    _seed(tmp_path)
    out = export_static_html(tmp_path, tmp_path / "export.html")
    html = out.read_text(encoding="utf-8")
    assert "data:image/png;base64," not in html


def _static_data(html: str) -> dict:  # type: ignore[type-arg]
    match = re.search(r"window\.STATIC_DATA = (.*);</script>", html)
    assert match is not None
    return json.loads(match.group(1))  # type: ignore[no-any-return]


def test_export_holds_every_decision_past_the_http_pages_default_limit(tmp_path: Path) -> None:
    db_mgr = DatabaseManager(tmp_path / ".taskmanager")
    db_mgr.init_all()
    node_repo = NodeRepository(db_mgr)
    # The export lists every decision, unpaginated, where the HTTP page cuts off at 50.
    ids = [f"decision-{i}" for i in range(60)]
    for node_id in ids:
        node_repo.save_node(
            Node(id=node_id, kind=NodeKind.DECISION, title=node_id, status=DecisionStatus.OPEN)
        )

    out = export_static_html(tmp_path, tmp_path / "export.html")
    data = _static_data(out.read_text(encoding="utf-8"))

    assert {d["id"] for d in data["estate"]["decisions"]} == set(ids)
    assert set(ids) <= set(data["bodies"])


def test_a_section_holding_script_markup_stays_text_in_the_export(tmp_path: Path) -> None:
    db_mgr = DatabaseManager(tmp_path / ".taskmanager")
    db_mgr.init_all()
    node_repo = NodeRepository(db_mgr)
    node_repo.save_node(Node(id="SPEC", kind=NodeKind.SPEC, title="Spec"))
    content = "</script><b>x</b> <!--<script>window.x=1</script>"
    node_repo.save_section(
        NodeSection(
            node_id="SPEC", section_key="context", ordinal=1, header="## Context", content=content
        )
    )

    html = export_static_html(tmp_path, tmp_path / "export.html").read_text(encoding="utf-8")

    embedded = html.split("window.STATIC_DATA = ", 1)[1].split(";</script>", 1)[0]
    assert "<" not in embedded
    assert _static_data(html)["bodies"]["SPEC"]["sections"][0]["content"] == content


def test_the_exports_events_are_the_live_windows_events_over_the_same_stores(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["init", "-C", str(tmp_path)]).exit_code == 0
    for slug in ("A", "B"):
        assert (
            runner.invoke(app, ["spec", "add", slug, "--slug", slug, "-C", str(tmp_path)]).exit_code
            == 0
        )

    html = export_static_html(tmp_path, tmp_path / "export.html").read_text(encoding="utf-8")

    container = create_container(tmp_path)
    ttl = ConfigStore(tmp_path).project().condition_ttl
    cache = container.get(CacheRepository)
    assets = tmp_path / ".taskmanager" / "assets"
    view = DisplayView(container.get(SnapshotBuilder), cache, ttl)
    repos = BodyRepos(
        node_repo=container.get(NodeRepository),
        job_repo=container.get(JobRepository),
        cache=cache,
        condition_ttl=ttl,
        assets_dir=assets,
    )
    expected = events_in(Window(), (view, repos), archive_stores(tmp_path, cache, ttl, assets))

    assert expected["events"]
    assert _static_data(html)["events"] == expected


def test_a_sections_own_markdown_image_embeds_as_a_data_uri(tmp_path: Path) -> None:
    db_mgr = DatabaseManager(tmp_path / ".taskmanager")
    db_mgr.init_all()
    node_repo = NodeRepository(db_mgr)
    node_repo.save_node(Node(id="SPEC", kind=NodeKind.SPEC, title="Spec"))
    (tmp_path / "shot.png").write_bytes(_PNG_1PX)
    node_repo.save_section(
        NodeSection(
            node_id="SPEC",
            section_key="context",
            ordinal=1,
            header="## Context",
            content="![capture](shot.png)",
        )
    )

    html = export_static_html(tmp_path, tmp_path / "export.html").read_text(encoding="utf-8")

    content = _static_data(html)["bodies"]["SPEC"]["sections"][0]["content"]
    assert content.startswith("![capture](data:image/png;base64,")


def test_marked_and_purify_embed_as_data_urls(tmp_path: Path) -> None:
    db_mgr = DatabaseManager(tmp_path / ".taskmanager")
    db_mgr.init_all()

    html = export_static_html(tmp_path, tmp_path / "export.html").read_text(encoding="utf-8")

    assert 'src="/vendor/' not in html
    assert len(re.findall(r'<script src="data:text/javascript;base64,', html)) == 2


def test_the_export_holds_every_event_past_the_live_windows_cap(tmp_path: Path) -> None:
    _seed(tmp_path)
    count = MAX_EVENTS + 3
    with DatabaseManager(tmp_path / ".taskmanager").get_ledger_connection() as conn:
        conn.executemany(
            "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, payload_json, "
            "diff_json) VALUES (?, 'a1', 'task update', 'SPEC', '{}', '{}')",
            [(f"2026-01-01T00:00:00.{i:06d}+00:00",) for i in range(count)],
        )
        conn.commit()

    html = export_static_html(tmp_path, tmp_path / "export.html").read_text(encoding="utf-8")

    events = _static_data(html)["events"]
    assert events["total"] == len(events["events"]) >= count
