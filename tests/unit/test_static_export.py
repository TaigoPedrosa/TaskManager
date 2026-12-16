"""Attachment embedding in the static export (§4): image attachments up to 2 MB ship as
`data:` URIs; larger or missing ones stay name-only links the page renders without a server."""

import json
import re
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from claims_estate import archive_template, copy_estate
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
from taskmanager.web import app as web_app
from taskmanager.web import events as events_module
from taskmanager.web.archived import archive_stores, close_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.events import Window, events_in
from taskmanager.web.static_export import export_static_html

_PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de000000174944415478da62fcffff3f0305050005000500a0e0d9670000"
    "0000000049454e44ae426082"
)


@pytest.fixture(scope="module")
def archived_template(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return archive_template(estate_template, tmp_path_factory)


@pytest.fixture
def estate(archived_template: Path, tmp_path: Path) -> Path:
    return copy_estate(archived_template, tmp_path)


@contextmanager
def _nodes(root: Path) -> Iterator[NodeRepository]:
    with DatabaseManager(root / ".taskmanager") as db_mgr:
        yield NodeRepository(db_mgr)


def _seed(root: Path) -> None:
    asset_name, mime = store_asset(root / ".taskmanager" / "assets", _write_source(root))
    with _nodes(root) as node_repo:
        node_repo.save_node(Node(id="SPEC", kind=NodeKind.SPEC, title="Spec"))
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


def test_small_image_attachment_embeds_as_data_uri(estate: Path) -> None:
    _seed(estate)
    out = export_static_html(estate, estate / "export.html")
    html = out.read_text(encoding="utf-8")
    assert "data:image/png;base64," in html


def test_a_decisions_image_attachment_embeds_in_the_estate_document(estate: Path) -> None:
    asset_name, mime = store_asset(estate / ".taskmanager" / "assets", _write_source(estate))
    with _nodes(estate) as node_repo:
        node_repo.save_node(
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

    out = export_static_html(estate, estate / "export.html")
    data = _static_data(out.read_text(encoding="utf-8"))

    [decision] = data["estate"]["decisions"]
    assert decision["attachments"][0]["data_uri"].startswith("data:image/png;base64,")


def test_oversized_attachment_is_not_embedded(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import taskmanager.web.static_export as static_export_mod

    monkeypatch.setattr(static_export_mod, "_MAX_INLINE_ASSET_BYTES", 1)
    _seed(estate)
    out = export_static_html(estate, estate / "export.html")
    html = out.read_text(encoding="utf-8")
    assert "data:image/png;base64," not in html


def _static_data(html: str) -> dict:  # type: ignore[type-arg]
    match = re.search(r"window\.STATIC_DATA = (.*);</script>", html)
    assert match is not None
    return json.loads(match.group(1))  # type: ignore[no-any-return]


def test_export_holds_every_decision_past_the_http_pages_default_limit(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_app, "_DEFAULT_DECISIONS_LIMIT", 2)
    # The export lists every decision, unpaginated, where the HTTP page cuts off at its limit.
    ids = [f"decision-{i}" for i in range(3)]
    with _nodes(estate) as node_repo:
        for node_id in ids:
            node_repo.save_node(
                Node(id=node_id, kind=NodeKind.DECISION, title=node_id, status=DecisionStatus.OPEN)
            )

    out = export_static_html(estate, estate / "export.html")
    data = _static_data(out.read_text(encoding="utf-8"))

    assert {d["id"] for d in data["estate"]["decisions"]} == set(ids)
    assert set(ids) <= set(data["bodies"])


def test_a_section_holding_script_markup_stays_text_in_the_export(estate: Path) -> None:
    content = "</script><b>x</b> <!--<script>window.x=1</script>"
    with _nodes(estate) as node_repo:
        node_repo.save_node(Node(id="SPEC", kind=NodeKind.SPEC, title="Spec"))
        node_repo.save_section(
            NodeSection(
                node_id="SPEC",
                section_key="context",
                ordinal=1,
                header="## Context",
                content=content,
            )
        )

    html = export_static_html(estate, estate / "export.html").read_text(encoding="utf-8")

    embedded = html.split("window.STATIC_DATA = ", 1)[1].split(";</script>", 1)[0]
    assert "<" not in embedded
    assert _static_data(html)["bodies"]["SPEC"]["sections"][0]["content"] == content


def test_the_exports_events_are_the_live_windows_events_over_the_same_stores(
    estate: Path,
) -> None:
    runner = CliRunner()
    for slug in ("A", "B"):
        assert (
            runner.invoke(app, ["spec", "add", slug, "--slug", slug, "-C", str(estate)]).exit_code
            == 0
        )

    html = export_static_html(estate, estate / "export.html").read_text(encoding="utf-8")

    ttl = ConfigStore(estate).project().condition_ttl
    assets = estate / ".taskmanager" / "assets"
    with closing(create_container(estate)) as container:
        cache = container.get(CacheRepository)
        view = DisplayView(container.get(SnapshotBuilder), cache, ttl)
        repos = BodyRepos(
            node_repo=container.get(NodeRepository),
            job_repo=container.get(JobRepository),
            cache=cache,
            condition_ttl=ttl,
            assets_dir=assets,
        )
        cold = archive_stores(estate, cache, ttl, assets)
        try:
            expected = events_in(Window(), (view, repos), cold)
        finally:
            close_stores(cold)

    assert expected["events"]
    assert _static_data(html)["events"] == expected


def test_a_sections_own_markdown_image_embeds_as_a_data_uri(estate: Path) -> None:
    (estate / "shot.png").write_bytes(_PNG_1PX)
    with _nodes(estate) as node_repo:
        node_repo.save_node(Node(id="SPEC", kind=NodeKind.SPEC, title="Spec"))
        node_repo.save_section(
            NodeSection(
                node_id="SPEC",
                section_key="context",
                ordinal=1,
                header="## Context",
                content="![capture](shot.png)",
            )
        )

    html = export_static_html(estate, estate / "export.html").read_text(encoding="utf-8")

    content = _static_data(html)["bodies"]["SPEC"]["sections"][0]["content"]
    assert content.startswith("![capture](data:image/png;base64,")


def test_marked_and_purify_embed_as_data_urls(estate: Path) -> None:
    html = export_static_html(estate, estate / "export.html").read_text(encoding="utf-8")

    assert 'src="/vendor/' not in html
    assert len(re.findall(r'<script src="data:text/javascript;base64,', html)) == 2


def test_the_export_holds_every_event_past_the_live_windows_cap(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(estate)
    monkeypatch.setattr(events_module, "MAX_EVENTS", 2)
    count = events_module.MAX_EVENTS + 3
    with (
        DatabaseManager(estate / ".taskmanager") as db_mgr,
        db_mgr.get_ledger_connection() as conn,
    ):
        conn.executemany(
            "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, payload_json, "
            "diff_json) VALUES (?, 'a1', 'task update', 'SPEC', '{}', '{}')",
            [(f"2026-01-01T00:00:00.{i:06d}+00:00",) for i in range(count)],
        )
        conn.commit()

    html = export_static_html(estate, estate / "export.html").read_text(encoding="utf-8")

    events = _static_data(html)["events"]
    assert events["total"] == len(events["events"]) >= count
