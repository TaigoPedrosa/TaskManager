"""Static standalone HTML generator for TaskManager offline visualizer.

Builds `STATIC_DATA` -- `{estate, events, bodies}` -- from `estate.py`, `events.py` and
`bodies.py` directly, the read path `/ws` shares, rather than driving the HTTP app through a
`TestClient`.
"""

import base64
import mimetypes
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dishka import Container

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.assets import ASSET_NAME_RE
from taskmanager.engine.config import ConfigStore, project_name
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web.app import VENDOR_DIR
from taskmanager.web.archived import Stores, archive_stores, bodies_with_archive, close_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.estate import build_estate
from taskmanager.web.events import Window, events_in
from taskmanager.web.ui import get_web_html

# Above this, an attachment ships as a name-only link in the static export rather than
# bloating a single HTML file that has to stay under the artifact size limit.
_MAX_INLINE_ASSET_BYTES = 2 * 1024 * 1024

# A section's own markdown image, e.g. ![home capture](evidence/home-1440.png): the browser
# renders this from the raw markdown client-side (marked.parse), so unlike an attachment there
# is no server-side rewrite step to skip in static mode -- the path is either embedded here,
# at export time, or it is a broken image with no project tree beneath it to resolve against.
_MD_IMAGE_RE = re.compile(r"(!\[[^\]]*\]\()([^)\s]+)(\))")

# A `data:` src rather than an inline body: the script's bytes never pass through the HTML
# parser, so no `</script>` or `<!--` inside a library can end or swallow the element.
_VENDOR_SCRIPT_RE = re.compile(r'<script src="/vendor/([\w-]+\.min\.js)"></script>')


def _embed_vendor_script(match: re.Match[str]) -> str:
    data = base64.b64encode((VENDOR_DIR / match.group(1)).read_bytes()).decode("ascii")
    return f'<script src="data:text/javascript;base64,{data}"></script>'


def _embed_attachments(attachments: list[dict[str, Any]], project_root: Path) -> None:
    assets_dir = project_root / ".taskmanager" / "assets"
    for entry in attachments:
        # Same pattern `/assets/{name}` enforces: a node's `attachments` frontmatter is
        # attacker-writable through `PATCH /api/nodes/{id}`, so an unvalidated name here
        # would let the export join `../../elsewhere` onto `assets_dir` and embed a file
        # from outside the project as a `data:` URI.
        if not ASSET_NAME_RE.fullmatch(entry.get("asset") or ""):
            continue
        asset_path = assets_dir / entry["asset"]
        mime = entry.get("mime") or mimetypes.guess_type(entry["asset"])[0] or ""
        if not mime.startswith("image/") or not asset_path.is_file():
            continue
        if asset_path.stat().st_size > _MAX_INLINE_ASSET_BYTES:
            continue
        data = base64.b64encode(asset_path.read_bytes()).decode("ascii")
        entry["data_uri"] = f"data:{mime};base64,{data}"


def _embed_one_image(match: re.Match[str], root: Path) -> str:
    src = match.group(2)
    if re.match(r"^(https?:|data:)", src) or src.startswith("/assets/"):
        return match.group(0)
    try:
        candidate = (root / src).resolve()
    except OSError, ValueError:
        return match.group(0)
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return match.group(0)
    mime = mimetypes.guess_type(candidate.name)[0] or ""
    if not mime.startswith("image/") or candidate.stat().st_size > _MAX_INLINE_ASSET_BYTES:
        return match.group(0)
    data = base64.b64encode(candidate.read_bytes()).decode("ascii")
    return f"{match.group(1)}data:{mime};base64,{data}{match.group(3)}"


def _embed_section_images(sections: list[dict[str, Any]], root: Path) -> None:
    for section in sections:
        content = section.get("content")
        if content:
            section["content"] = _MD_IMAGE_RE.sub(lambda m: _embed_one_image(m, root), content)


def export_static_html(project_root: Path, output_file: Path) -> Path:
    container = create_container(project_root)
    try:
        return _export(project_root, output_file, container)
    finally:
        container.close()


def _export(project_root: Path, output_file: Path, container: Container) -> Path:
    assets_dir = project_root / ".taskmanager" / "assets"
    node_repo = container.get(NodeRepository)
    job_repo = container.get(JobRepository)
    cache = container.get(CacheRepository)
    snapshots = container.get(SnapshotBuilder)
    config = ConfigStore(project_root).project()
    condition_ttl = config.condition_ttl

    view = DisplayView(snapshots, cache, condition_ttl)
    repos = BodyRepos(
        node_repo=node_repo,
        job_repo=job_repo,
        cache=cache,
        condition_ttl=condition_ttl,
        assets_dir=assets_dir,
    )
    hot: Stores = (view, repos)
    cold = archive_stores(project_root, cache, condition_ttl, assets_dir)
    try:
        return _render(project_root, output_file, hot, cold)
    finally:
        close_stores(cold)


def _render(project_root: Path, output_file: Path, hot: Stores, cold: Stores) -> Path:
    view, repos = hot
    estate = build_estate(hot, cold, datetime.now(tz=UTC))
    # Decisions are nodes of the graph too, so one id list reaches every body the page opens.
    ids = [*view.snapshot.graph_data().nodes, *cold[0].snapshot.graph_data().nodes]
    bodies = bodies_with_archive(view, repos, ids, lambda: cold)

    for body in bodies.values():
        _embed_attachments(
            (body.get("node") or {}).get("frontmatter", {}).get("attachments") or [], project_root
        )
    for decision in estate["decisions"]:
        _embed_attachments(decision["attachments"], project_root)
    root = project_root.resolve()
    for body in bodies.values():
        _embed_section_images(body.get("sections") or [], root)

    # Uncapped: the page filters this list itself, so an older range and an older event's panel
    # need the events the live server would read for them.
    initial_data = {
        "estate": estate,
        "events": events_in(Window(), hot, cold, uncapped=True),
        "bodies": bodies,
    }

    html_content = _VENDOR_SCRIPT_RE.sub(
        _embed_vendor_script, get_web_html(project_name(project_root), initial_data=initial_data)
    )
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(html_content, encoding="utf-8")
    return output_file
