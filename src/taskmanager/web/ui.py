"""Assembles the web client page from taskmanager/web/static/ into one document.

The static files are plain HTML/CSS/JS (no template braces to double), inlined in a fixed
order so the served page and the static export both stay a single self-contained document.
"""

import base64
import hashlib
import html as html_lib
import json
from functools import cache
from importlib.resources import files
from importlib.resources.abc import Traversable
from typing import Any

# The client files share one global scope: later ones call functions earlier ones define at
# top level, the constraint plain sequential <script> tags impose in the browser.
_JS_FILES = (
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
    "settings.js",
    "main.js",
)

# (CSS family, weight, file). The mono family is `JBM`, the name the design's CSS uses.
_FONTS = (
    ("Geist", 400, "Geist-Regular"),
    ("Geist", 500, "Geist-Medium"),
    ("Geist", 600, "Geist-SemiBold"),
    ("JBM", 400, "JetBrainsMono-Regular"),
    ("JBM", 500, "JetBrainsMono-Medium"),
    ("JBM", 700, "JetBrainsMono-Bold"),
)


def _static(*parts: str) -> Traversable:
    return files("taskmanager.web").joinpath("static", *parts)


def _read_static(*parts: str) -> str:
    return _static(*parts).read_text(encoding="utf-8")


def _font_css() -> str:
    rules = []
    for family, weight, name in _FONTS:
        data = base64.b64encode(_static("vendor", "fonts", f"{name}.woff2").read_bytes()).decode()
        rules.append(
            f"@font-face{{font-family:{family};font-weight:{weight};"
            f'src:url(data:font/woff2;base64,{data}) format("woff2")}}'
        )
    return "\n".join(rules)


def _script_json(value: Any) -> str:
    # Every `<` is escaped, not only `</`: a `<!--` followed by `<script` switches the HTML
    # parser into a state where even the tag's own `</script>` no longer closes it. `<` only
    # occurs inside JSON strings, where `<` decodes to the same character.
    return json.dumps(value).replace("<", "\\u003c")


def _inlined() -> list[str]:
    """Every file `get_web_html` inlines, in the order it inlines them."""
    return [
        _read_static("index.html"),
        _read_static("tokens.css"),
        _read_static("icons.json"),
        _font_css(),
        *(_read_static("js", name) for name in _JS_FILES),
    ]


@cache
def bundle_hash() -> str:
    """The build a page was served from, which a live frame names so a page of another build
    reloads. Once per process: the files do not change under a running server."""
    digest = hashlib.sha256()
    for part in _inlined():
        digest.update(part.encode("utf-8"))
    return digest.hexdigest()


def get_web_html(
    project_name: str = "TaskManager", initial_data: dict[str, Any] | None = None
) -> str:
    # A section's own content is user-writable and ends up inside `initial_data` verbatim, in
    # the one output (the static export) that has no server left to sanitise on the way out.
    static_data = (
        f"<script>window.STATIC_DATA = {_script_json(initial_data)};</script>"
        if initial_data is not None
        else ""
    )
    icons = _script_json(json.loads(_read_static("icons.json")))

    html = _read_static("index.html")
    html = html.replace("<!--slot:tokens-css-->", _read_static("tokens.css"))
    html = html.replace("<!--slot:font-css-->", _font_css())
    html = html.replace("<!--slot:icons-->", f"<script>window.ICONS = {icons};</script>")
    html = html.replace("<!--slot:static-data-->", static_data)
    html = html.replace(
        "<!--slot:bundle-->", f"<script>window.BUNDLE = {json.dumps(bundle_hash())};</script>"
    )
    html = html.replace("<!--slot:project-name-->", html_lib.escape(project_name))
    for name in _JS_FILES:
        html = html.replace(f"<!--slot:js-{name.removesuffix('.js')}-->", _read_static("js", name))
    return html
