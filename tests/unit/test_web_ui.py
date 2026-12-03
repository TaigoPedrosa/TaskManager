import base64
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from taskmanager.db.connection import DatabaseManager
from taskmanager.web.static_export import export_static_html
from taskmanager.web.ui import get_web_html


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to syntax-check the page")
def test_page_scripts_parse(tmp_path: Path) -> None:
    scripts = re.findall(r"<script>(.*?)</script>", get_web_html(), re.DOTALL)
    script_file = tmp_path / "page.js"
    script_file.write_text("\n;\n".join(scripts), encoding="utf-8")

    result = subprocess.run(
        ["node", "--check", str(script_file)], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr


def test_static_data_escapes_a_closing_script_tag_inside_section_content() -> None:
    # A section's content is user-writable (`PUT /api/nodes/{id}/sections/{key}`) and lands in
    # `initial_data` verbatim; an unescaped `</script>` in it closes the tag early and runs
    # whatever text follows as markup, in the one output (the static export) with no server
    # left on the way out to sanitise it.
    html = get_web_html(initial_data={"tree": [], "details": {"x": "</script><img src=x>"}})
    assert "</script><img" not in html
    assert "\\u003c/script>\\u003cimg" in html


def test_static_data_survives_a_comment_open_followed_by_a_script_open() -> None:
    # `<!--` then `<script` puts the HTML parser in the double-escaped state, where the data
    # tag's own `</script>` no longer closes it.
    html = get_web_html(initial_data={"t": "a <!-- <script> b"})
    data_tag = re.search(r"<script>window\.STATIC_DATA = (.*?);</script>", html)
    assert data_tag is not None
    assert "<" not in data_tag.group(1)
    assert json.loads(data_tag.group(1)) == {"t": "a <!-- <script> b"}


def test_static_data_holding_a_slot_marker_stays_text() -> None:
    text = "see <!--slot:js-main--> and <!--slot:icons-->"
    html = get_web_html(initial_data={"t": text})
    data_tag = re.search(r"<script>window\.STATIC_DATA = (.*?);</script>", html)
    assert data_tag is not None
    assert json.loads(data_tag.group(1)) == {"t": text}


CLIENT_FILES = (
    "model.js",
    "store.js",
    "kit.js",
    "panel.js",
    "now.js",
    "decisions.js",
    "specs.js",
    "map.js",
    "stats.js",
    "timeline.js",
    "main.js",
)
FONT_FILES = (
    "Geist-Regular",
    "Geist-Medium",
    "Geist-SemiBold",
    "JetBrainsMono-Regular",
    "JetBrainsMono-Medium",
    "JetBrainsMono-Bold",
)


def test_the_page_inlines_the_client_files_in_the_contract_order() -> None:
    html = get_web_html()
    needles = [
        "const store = (() => {",
        "const PANEL_ITEMS = {",
        "function renderNow(root)",
        "function renderDecisions(root)",
        "function renderSpecs(root)",
        "function renderMap(root)",
        "function renderStats(root)",
        "function renderTimeline(root)",
        "const VIEWS = {",
    ]
    positions = [html.index(needle) for needle in needles]
    assert positions == sorted(positions)
    assert [m for m in re.findall(r"<!--slot:[\w-]+-->", html)] == []


def test_the_page_inlines_the_tokens_and_the_icon_map() -> None:
    from importlib.resources import files

    static = files("taskmanager.web").joinpath("static")
    html = get_web_html()
    assert static.joinpath("tokens.css").read_text(encoding="utf-8") in html
    match = re.search(r"<script>window\.ICONS = (.*?);</script>", html)
    assert match is not None
    icons = json.loads(match.group(1))
    assert icons == json.loads(static.joinpath("icons.json").read_text(encoding="utf-8"))
    assert {"arrow-right", "circle-check"} <= set(icons)


def test_the_fonts_are_inlined_as_woff2_data_urls() -> None:
    faces = re.findall(
        r"@font-face\{font-family:(\w+);font-weight:(\d+);"
        r'src:url\(data:font/woff2;base64,([A-Za-z0-9+/=]+)\) format\("woff2"\)\}',
        get_web_html(),
    )
    assert [(family, int(weight)) for family, weight, _ in faces] == [
        ("Geist", 400),
        ("Geist", 500),
        ("Geist", 600),
        ("JBM", 400),
        ("JBM", 500),
        ("JBM", 700),
    ]
    for _, _, data in faces:
        assert base64.b64decode(data)[:4] == b"wOF2"


def test_markdown_libraries_load_by_script_src_and_v1_graph_library_is_gone() -> None:
    html = get_web_html()
    assert '<script src="/vendor/marked.min.js"></script>' in html
    assert '<script src="/vendor/purify.min.js"></script>' in html
    assert "vis-network" not in html


def test_the_page_imports_nothing_from_the_enums_module() -> None:
    from taskmanager.web import ui

    assert "enums" not in Path(ui.__file__).read_text(encoding="utf-8")


def test_the_title_is_the_estate_name_alone_escaped() -> None:
    assert "<title>A &amp; &lt;b&gt;</title>" in get_web_html("A & <b>")


def test_static_files_are_packaged_and_resolve_at_runtime() -> None:
    from importlib.resources import files

    static_dir = files("taskmanager.web").joinpath("static")
    for name in ("index.html", "tokens.css", "icons.json"):
        assert static_dir.joinpath(name).is_file(), f"{name} did not ship"
    for name in CLIENT_FILES:
        assert static_dir.joinpath("js", name).is_file(), f"js/{name} did not ship"
    fonts = static_dir.joinpath("vendor", "fonts")
    for name in FONT_FILES:
        assert fonts.joinpath(f"{name}.woff2").is_file(), f"{name}.woff2 did not ship"
    for licence in (
        fonts.joinpath("Geist-OFL.txt"),
        fonts.joinpath("JetBrainsMono-OFL.txt"),
        static_dir.joinpath("vendor", "lucide.LICENSE"),
    ):
        assert licence.is_file(), f"{licence.name} did not ship"


def _tokens() -> dict[str, str]:
    from importlib.resources import files

    css = files("taskmanager.web").joinpath("static", "tokens.css").read_text(encoding="utf-8")
    return dict(re.findall(r"--([\w-]+):(#[0-9A-Fa-f]{6})\b", css))


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


# Each pair the design's CSS draws: text on its background, then icons on theirs.
TEXT_ON = {
    "bg": ("text", "sec", "blue", "needs", "held", "done", "rec", "red"),
    "alt": ("text", "sec"),
    "sel": ("text", "sec", "blue"),
    "rule": ("text", "sec"),
    "chosen": ("text",),
    "hl": ("text",),
    "blue": ("bg",),
    "needs": ("bg",),
    "held": ("bg",),
}
ICON_ON = {
    "bg": ("grey", "s-implement", "s-review", "s-fix", "s-merge"),
    "alt": ("grey",),
}


def test_every_text_and_background_pair_the_tokens_define_meets_wcag_aa() -> None:
    tokens = _tokens()
    pairs = [(fg, bg, 4.5) for bg, fgs in TEXT_ON.items() for fg in fgs]
    pairs += [(fg, bg, 3.0) for bg, fgs in ICON_ON.items() for fg in fgs]
    pairs += [
        (name, name.removesuffix("-fg") + "-bg", 4.5) for name in tokens if name.endswith("-fg")
    ]
    assert {"ready-fg", "h-claude-code-fg", "needs-fg", "code-fg"} <= {fg for fg, _, _ in pairs}
    for fg, bg, floor in pairs:
        ratio = _contrast(tokens[fg], tokens[bg])
        assert ratio >= floor, (
            f"{fg} {tokens[fg]} on {bg} {tokens[bg]} is {ratio:.2f}:1, below {floor}"
        )


def test_the_ready_tone_and_the_faint_rules_hold_their_colours() -> None:
    tokens = _tokens()
    assert (tokens["ready-fg"], tokens["ready-bg"], tokens["ready-bd"]) == (
        "#1E6B3A",
        "#EAF6EE",
        "#BFE3CB",
    )
    assert (tokens["rule"], tokens["border"]) == ("#EEF0F2", "#E5E8EB")


def test_page_carries_an_inline_favicon_so_the_browser_never_requests_favicon_ico() -> None:
    # Without a <link rel="icon">, a browser falls back to GET /favicon.ico, a 404 console
    # error on `tm web` and on a served export alike.
    assert re.search(r'<link rel="icon" id="fav" href="data:image/svg\+xml,', get_web_html())


def test_the_exported_page_loads_no_tailwind_cdn_script(tmp_path: Path) -> None:
    DatabaseManager(tmp_path / ".taskmanager").init_all()
    html = export_static_html(tmp_path, tmp_path / "export.html").read_text(encoding="utf-8")
    assert "cdn.tailwindcss.com" not in html
