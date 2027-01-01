"""Preload hints and precache for the client chunks (#4320, #4007 slice 3).

The LiveView's first render knows which chunks the page uses: the head carries
``<link rel="preload" as="script">`` for each, with the CSP nonce and the same
URL the core's loader requests (``data-djust-chunks``), so a page that uses a
chunk does not wait an extra round trip before it binds. ``generate_sw``
precaches the bundle the LiveView injects and every chunk, at those URLs.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest
from django.test import RequestFactory, override_settings

import djust
from djust._internal.transport.client_chunks import (
    CLIENT_CHUNKS,
    chunks_for_first_render,
    chunks_in_markup,
)
from djust.config import config
from djust.mixins.post_processing import PostProcessingMixin, _mask_document_text

ROOT = Path(__file__).resolve().parents[2]
V = f"?v={djust.__version__}"


class _View(PostProcessingMixin):
    def get_debug_info(self) -> dict:
        return {}


class _Uploads:
    def get_upload_state(self) -> Dict[str, Any]:
        return {"avatar": {"config": {}}}


def _render(body: str, *, request: Any = None, view: Any = None) -> str:
    view = view or _View()
    if request is not None:
        view.request = request
    return view._inject_client_script(
        f"<!DOCTYPE html><html><head><title>t</title></head><body>{body}</body></html>"
    )


def _preloads(out: str) -> List[str]:
    return re.findall(r'<link rel="preload" as="script" href="([^"]*)"[^>]*>', out)


def _chunk_map(out: str) -> Dict[str, str]:
    m = re.search(r'data-djust-chunks="([^"]*)"', out)
    assert m, out
    return json.loads(html.unescape(m.group(1)))


@pytest.fixture
def full_bundle():
    previous = config.get("client_bundle")
    config.set("client_bundle", "full")
    try:
        yield
    finally:
        config.set("client_bundle", previous)


@override_settings(DEBUG=False)
def test_first_render_preloads_its_chunks_in_the_head_with_the_nonce():
    request = RequestFactory().get("/")
    request.csp_nonce = "n0nce"  # type: ignore[attr-defined]
    out = _render(
        '<div dj-view="a.V"><dialog dj-dialog="open"></dialog><ul dj-flip></ul></div>',
        request=request,
    )
    head = out[: out.index("</head>")]
    links = re.findall(r'<link rel="preload" as="script"[^>]*>', head)
    assert links == [
        f'<link rel="preload" as="script" href="/static/djust/chunks/flip.min.js{V}" nonce="n0nce">',
        f'<link rel="preload" as="script" href="/static/djust/chunks/dialog.min.js{V}" nonce="n0nce">',
    ]
    # The loader requests exactly these URLs, so it reuses the preloaded responses.
    chunks = _chunk_map(out)
    assert _preloads(out) == [chunks["flip"], chunks["dialog"]]


@override_settings(DEBUG=False)
def test_a_page_using_no_chunk_preloads_nothing():
    out = _render('<div dj-view="a.V"><button dj-click="go">x</button></div>')
    assert _preloads(out) == []


@override_settings(DEBUG=False)
def test_the_full_bundle_preloads_nothing(full_bundle):
    out = _render('<div dj-view="a.V"><ul dj-flip></ul></div>')
    assert _preloads(out) == []
    assert "data-djust-chunks" not in out


@override_settings(DEBUG=True)
def test_debug_preloads_the_error_overlay():
    out = _render('<div dj-view="a.V"></div>')
    assert _preloads(out) == [f"/static/djust/chunks/error-overlay.js{V}"]


@override_settings(DEBUG=False)
def test_a_view_declaring_uploads_preloads_the_uploads_chunk():
    view = _View()
    view._upload_manager = _Uploads()  # type: ignore[attr-defined]
    out = _render('<div dj-view="a.V"></div>', view=view)
    assert _preloads(out) == [f"/static/djust/chunks/uploads.min.js{V}"]


@override_settings(DEBUG=False)
def test_markers_in_scripts_comments_and_text_do_not_preload():
    out = _render(
        '<div dj-view="a.V"><script>const s = "<ul dj-flip>";</script>'
        "<!-- <dialog dj-dialog> --><pre>&lt;div dj-virtual&gt;</pre>"
        "<textarea><a dj-prefetch href=/x>x</a></textarea></div>"
    )
    assert _preloads(out) == []


@override_settings(DEBUG=False)
def test_template_and_noscript_content_is_not_preloaded():
    out = _render(
        '<div dj-view="a.V"><template><ul dj-flip></ul></template>'
        '<noscript><dialog dj-dialog="open"></dialog></noscript></div>'
    )
    assert _preloads(out) == []


def test_attribute_names_match_in_any_case():
    assert chunks_in_markup('<a href="/x" DJ-PREFETCH>x</a><UL Dj-Flip></UL>') == {
        "prefetch",
        "flip",
    }


@pytest.mark.parametrize(
    "page",
    [
        '<div dj-view="a.V"><p>Rows inserted, role="button" kept.</p>'
        '<span class="rte-toolbar" role="button">x</span><div class="combobox-option"></div></div>',
        "<div>" + "<p class=card>text</p>" * 200 + "</div>",
    ],
)
def test_a_featureless_page_skips_the_tag_scan(monkeypatch, page):
    import djust._internal.transport.client_chunks as cc

    class _NoScan:
        def finditer(self, *_a: Any) -> Any:
            raise AssertionError("tag scan ran on a page with no marker")

    monkeypatch.setattr(cc, "_TAG_RE", _NoScan())
    assert chunks_in_markup(_mask_document_text(page)) == frozenset()


def test_no_head_no_preload():
    out = _View()._inject_client_script('<div dj-view="a.V"><ul dj-flip></ul></div>')
    assert _preloads(out) == []


@pytest.mark.parametrize(
    ("markup", "chunk"),
    [
        ('<input type="file" dj-upload="avatar">', "uploads"),
        ("<div dj-upload-drop='avatar'></div>", "uploads"),
        ('<div dj-virtual="items"></div>', "virtual-list"),
        ('<div dj-hook="CursorOverlay"></div>', "cursor-overlay"),
        ('<div id="dj-tutorial-bubble"></div>', "tutorial"),
        ('<div class="x combobox"></div>', "component-behaviors"),
        ("<div class=kanban></div>", "component-behaviors"),
        ('<div role="tablist"></div>', "keyboard-nav"),
        ('<div class="dj-modal"></div>', "keyboard-nav"),
        ("<ul dj-flip></ul>", "flip"),
        ('<div dj-transition="a b c"></div>', "transitions"),
        ('<li dj-remove="fade"></li>', "transitions"),
        ('<ul dj-transition-group="a | b"></ul>', "transitions"),
        ('<ul dj-viewport-bottom="more"></ul>', "infinite-scroll"),
        ('<a href="/x" dj-prefetch>x</a>', "prefetch"),
        ('<link dj-track-static rel="stylesheet" href="/a.css">', "track-static"),
        ('<dialog dj-dialog="open"></dialog>', "dialog"),
        # #4519
        ('<button dj-click=\'[["show",{"to":"#m"}]]\'>open</button>', "js-commands"),
        ('<button dj-click="[[&quot;show&quot;,{}]]">open</button>', "js-commands"),
        ("<div data-dj-local='{\"open\":false}'></div>", "local-bindings"),
        ('<span data-dj-local-bind=\'{"hidden":"open"}\'></span>', "local-bindings"),
        ('<div dj-view="app.Widget" dj-lazy="click"></div>', "lazy-hydration"),
        ('<form data-draft-enabled="true" data-draft-key="k"></form>', "drafts"),
        ('<input name="x" data-draft="true">', "drafts"),
        ("<div data-draft-clear></div>", "drafts"),
        ('<div dj-hook="DjustWidget"></div>', "widgets"),
        ('<div dj-stream="feed"></div>', "streaming"),
        ('<div dj-view="app.C" data-djust-embedded="c1"></div>', "child-view"),
        ('<div dj-sticky-view="s1"></div>', "child-view"),
        ('<div dj-sticky-slot="s1"></div>', "child-view"),
        ('<div dj-mutation="on_change"></div>', "dj-mutation"),
        ('<form dj-no-submit="enter"></form>', "form-polish"),
        ("<form dj-trigger-action></form>", "form-polish"),
        ('<div data-djust-activity="tab1"></div>', "activity"),
        ('<dj-lazy-slot data-id="x"></dj-lazy-slot>', "lazy-fill"),
        ('<div dj-audio="{}"></div>', "audio"),
        ("<div dj-sticky-scroll></div>", "sticky-scroll"),
        ('<div id="dj-flash-container"></div>', "flash"),
        # #4526
        ('<canvas dj-hook="Chart"></canvas>', "hooks"),
        ('<input dj-model="q">', "model-binding"),
        ('<input dj-model.lazy="q">', "model-binding"),
        ('<input dj-model.debounce-300="q">', "model-binding"),
        ('<p dj-loading="save"></p>', "loading-states"),
        ('<button dj-click="save" dj-loading.disable>Save</button>', "loading-states"),
        ('<p dj-loading.for="save" dj-loading.class="busy"></p>', "loading-states"),
        ('<a dj-patch="?p=2">2</a>', "navigation"),
        ('<a dj-navigate="/b/">b</a>', "navigation"),
        ('<body hx-boost="true"></body>', "navigation"),
        ('<meta name="djust-auto-navigate" content="1">', "navigation"),
    ],
)
def test_each_element_marker_names_its_chunk(markup, chunk):
    # A hook that a chunk defines needs the hook code as well.
    also = {"hooks"} if chunk in ("cursor-overlay", "widgets") else set()
    assert chunks_in_markup(_mask_document_text(markup)) == {chunk} | also


@pytest.mark.parametrize(
    "markup",
    [
        '<div class="combobox-option"></div>',  # a longer class name
        '<div dj-virtual-item-height="20"></div>',  # a longer attribute
        '<div dj-dialog="open"></div>',  # dj-dialog serves <dialog> only
        '<button dj-prefetch="x">x</button>',  # dj-prefetch serves <a> only
        '<div title="dj-flip"></div>',  # an attribute value
        '<div role="button"></div>',
        '<button dj-click="save">Save</button>',  # plain handler, not JS command list
        '<div dj-lazy="click"></div>',  # dj-lazy without dj-view
        '<div dj-no-submit="enter"></div>',  # form-polish serves <form> only
        '<input data-draft="false">',  # only data-draft="true"
        '<div dj-hook-target="x"></div>',  # belongs to a dj-hook element
        '<input name="dj-model">',
        "<a dj-patch-reload>x</a>",
        '<input name="djust-auto-navigate">',  # the head's <meta> only
    ],
)
def test_near_misses_are_not_markers(markup):
    assert chunks_in_markup(_mask_document_text(markup)) == frozenset()


@override_settings(DEBUG=False)
def test_colocated_hook_script_tag_preloads_colocated_hooks():
    out = _render(
        '<div dj-view="a.V"><script type="djust/hook" data-hook="H">hook.mounted=function(){}</script></div>'
    )
    assert _preloads(out) == [f"/static/djust/chunks/colocated-hooks.min.js{V}"]

    commented = _render(
        '<div dj-view="a.V"><!-- <script type="djust/hook" data-hook="H"></script> --></div>'
    )
    assert _preloads(commented) == []


def test_page_triggers_and_order():
    assert chunks_for_first_render(
        "<dialog dj-dialog></dialog><ul dj-flip></ul>",
        declares_uploads=True,
        debug=True,
        strict_styles=True,
    ) == ["uploads", "error-overlay", "dj-style", "flip", "dialog"]


def test_python_markers_cover_every_loader_trigger():
    """Every chunk the loader can need from the page has a server-side rule, or is browser/runtime-only."""
    loader = (ROOT / "python/djust/static/djust/src/13c-chunk-loader.ts").read_text()
    sel = loader[loader.index("const _DJUST_CHUNK_SELECTORS: Params = {") :]
    sel = sel[: sel.index("\n};")]
    page = loader[loader.index("const _DJUST_CHUNK_PAGE_TRIGGERS: Params = {") :]
    page = page[: page.index("\n};")]
    runtime_only = {"server-functions", "dj-layout"}  # loaded on API call or server frame
    names = set(re.findall(r"^    '([\w-]+)':", sel + "\n" + page, re.MULTILINE))
    assert names | runtime_only == set(CLIENT_CHUNKS)
    from djust._internal.transport.client_chunks import _MARKERS

    browser_only = {"service-worker"}  # a worker's control of the page
    page_level = {"error-overlay", "dj-style", "colocated-hooks"}  # settings or raw <script> scan
    assert set(_MARKERS) | browser_only | page_level | runtime_only == set(CLIENT_CHUNKS)


# ---------------------------------------------------------------------------
# generate_sw precache
# ---------------------------------------------------------------------------


def _core_assets() -> List[str]:
    from djust.management.commands.generate_sw import Command

    return Command()._get_djust_core_assets()


@override_settings(DEBUG=False)
def test_generate_sw_precaches_the_injected_core_and_every_chunk():
    assets = _core_assets()
    assert assets[0] == f"/static/djust/client-core.min.js{V}"
    # Every chunk but the DEBUG-only error overlay.
    prod = [n for n in CLIENT_CHUNKS if n != "error-overlay"]
    chunk_assets = [f"/static/djust/chunks/{n}.min.js{V}" for n in prod]
    assert assets[1:] == chunk_assets
    # The same URLs the page requests.
    out = _render('<div dj-view="a.V"></div>')
    assert f'src="{assets[0]}"' in out.replace("&amp;", "&")
    page_chunks = _chunk_map(out)
    assert [page_chunks[n] for n in prod] == chunk_assets


@override_settings(DEBUG=True, DJUST_CONFIG={"debug_panel": False})
def test_generate_sw_precaches_the_error_overlay_under_debug():
    assets = _core_assets()
    assert assets[0] == f"/static/djust/client-core.js{V}"
    assert f"/static/djust/chunks/error-overlay.js{V}" in assets


@override_settings(DEBUG=False)
def test_generate_sw_precaches_the_full_bundle_when_injected(full_bundle):
    assets = _core_assets()
    assert assets[0] == f"/static/djust/client.min.js{V}"
    assert not any("/chunks/" in a for a in assets)
