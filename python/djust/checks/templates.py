"""djust system checks — template checks (T0xx) — template file scanning.

Split from the former monolithic ``checks.py`` (#1822). No behavior change.
"""

from djust._framework_code import is_djust_module
import ast
import inspect
import logging
import os
import re
import textwrap
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Optional, Sequence, Union, cast

from django.core.checks import CheckMessage, register

from djust.checks.utils import (
    DjustError,
    DjustInfo,
    DjustWarning,
    _is_check_suppressed,
    _iter_template_files,
    _get_template_dirs,
    _blank_template_comments,
    _strip_verbatim_blocks,
    _walk_subclasses,
    LineCounter,
    _LIVE_RENDER_TAG_RE,
    _LIVE_RENDER_STICKY_TRUTHY_RE,
    _LIVE_RENDER_STICKY_FALSY_RE,
)
from djust.checks.components import _routed_liveview_classes

logger = logging.getLogger(__name__)


# #2631: ``{{ }}`` dj-view values naming a variable djust NEVER injects. These
# three were documented as framework-provided (README / QUICKSTART / schema.py)
# for months and copied into real projects; a genuine user-supplied variable
# (``{{ view_path }}`` set in a shared base template, #395) is not matched.
_PHANTOM_VIEW_VAR_RE = re.compile(r"^\s*\{\{\s*(dj_view_id|view_name|view_id)\s*\}\}\s*$")

# Attribute-name boundaries (#3225): a bare ``dj-view`` substring also matched
# ``dj-viewport-bottom`` and ``dj-view-transitions``, so an infinite-scroll
# template counted as having a ``dj-view`` and T012 stayed silent.
_DJ_VIEW_RE = re.compile(r"(?<![\w-])dj-view(?![\w-])")


# ---------------------------------------------------------------------------
# Template checks (T0xx)
# ---------------------------------------------------------------------------

_DEPRECATED_ATTR_RE = re.compile(
    r"@(click|input|change|submit|blur|focus|keydown|keyup|mouseenter|mouseleave)="
)
_ALPINE_COMPONENT_RE = re.compile(r"(?<![\w-])x-data(?![\w-])")
# A070 / A071 — ``{% dj_activity %}`` block tag scanner (v0.7.0).
# Captures the raw argument list after the tag name so we can inspect it
# for a ``name=`` / first-positional string and detect missing / duplicate
# names without invoking the full Django template parser. Multi-line tag
# bodies are handled via ``re.DOTALL``.
_DJ_ACTIVITY_TAG_RE = re.compile(r"\{%\s*dj_activity\b([^%]*?)%\}", re.DOTALL)
# Activity name extractor. We accept three forms of the first argument:
#   group 1: double-quoted string literal -> "panel-name"
#   group 2: single-quoted string literal -> 'panel-name'
#   group 3: bare identifier or dotted path -> panel_name, view.panel_name
# A bare identifier is treated as "name present" but resolves at render
# time, so the A071 duplicate check cannot compare it to another tag's
# identifier — we skip A071 for identifier-form names. Only emit A070
# when NONE of the three groups match (truly missing name).
_DJ_ACTIVITY_NAME_RE = re.compile(
    r"""^\s*(?:name\s*=\s*)?(?:"([^"]+)"|'([^']+)'|([A-Za-z_][\w.]*))\s*(?:$|\s)"""
)
_DJ_ROOT_RE = re.compile(r"(?<![\w-])dj-root(?![\w-])")
_INCLUDE_RE = re.compile(r"\{%\s*include\s+")
_LIVEVIEW_CONTENT_RE = re.compile(r"\{\{\s*liveview_content\s*\|\s*safe\s*\}\}")
# S007 (#1821) — `{{ <expr>.client_name|safe }}` stored-XSS scanner. Upload
# entries (djust.uploads.UploadEntry, field defined at uploads/__init__.py:483)
# store the client-supplied filename UNSANITISED — auto-escaping is the only
# thing protecting templates that render `client_name`. Marking it `|safe`
# bypasses that protection, so an attacker-controlled filename containing
# `<script>...</script>` becomes a stored-XSS vector. We anchor on the
# `{{ ... }}` variable form (NOT a bare `client_name|safe` substring) and
# require `client_name` to be the rendered variable or its trailing attribute:
#   - `[\w.]*\bclient_name` matches `entry.client_name`,
#     `upload_entry.client_name`, `obj.uploads.0.client_name`, and bare
#     `client_name`.
#   - The `\b` word boundary rejects `notclient_name`; the trailing `\s*\|`
#     rejects `client_name_foo` (a different attribute sharing the prefix).
# Whitespace around `|` is tolerated (mirrors _LIVEVIEW_CONTENT_RE), so both
# `client_name|safe` and `client_name | safe` are flagged.
_CLIENT_NAME_SAFE_RE = re.compile(r"\{\{\s*[\w.]*\bclient_name\s*\|\s*safe\s*\}\}")
# T004 (#1809) — `document.addEventListener('djust:...')`. The matcher captures
# the event name (group 1) so the emission site can exempt the djust: events
# that djust itself dispatches on `document` (see _DOC_DISPATCHED_DJUST_EVENTS).
# Those listeners are CORRECT on `document`; flagging them and telling the user
# to switch to `window` would BREAK the listener (it would never fire).
_DOC_DJUST_EVENT_RE = re.compile(
    r"""document\s*\.\s*addEventListener\s*\(\s*['"]djust:([a-zA-Z0-9_-]*)"""
)
# Authoritative set of djust: events that the client bundle dispatches on
# `document` (NOT `window`). Sourced from client.js
# `document.dispatchEvent(new CustomEvent('djust:...'))` sites:
#   - 'djust:ws-reconnected'    python/djust/static/djust/client.js:670
#   - 'djust:hvr-applied'       python/djust/static/djust/client.js:1463
#   - 'djust:navigate-start'    python/djust/static/djust/client.js:10865
#   - 'djust:navigate-end'      python/djust/static/djust/client.js:10877
#   - 'djust:layout-changed'    python/djust/static/djust/client.js:13855
# (mirrored in src modules 03-websocket.ts / 18-navigation.ts / 40-dj-layout.ts).
# A listener for any of these on `document` is correct and must NOT trigger T004.
_DOC_DISPATCHED_DJUST_EVENTS = frozenset(
    {
        "ws-reconnected",
        "hvr-applied",
        "navigate-start",
        "navigate-end",
        "layout-changed",
    }
)
# Navigation-style attributes: ``data-view`` and the ``dj-value-view`` form that
# the click sends as an event param (#4237). The boundaries keep ``data-viewport``,
# ``data-views`` and ``dj-value-viewer`` from matching.
_NAV_DATA_ATTRS = re.compile(r"(?<![\w-])(?:data|dj-value)-(view|tab|page|section)(?![\w-])")
# T012 (#3225) — the attributes that only work inside a connected LiveView.
# Derived from the client's directive table in ``djust._internal.render.template_bindings``:
# every server-event directive (``DIRECTIVES``: dj-click, dj-viewport-bottom,
# dj-poll, dj-mounted, ...) plus the non-event attributes that send to the
# view (a model field, an upload slot). Every other attribute the client
# reads is listed in ``_T012_EXEMPT_ATTRIBUTES``;
# ``python/tests/test_checks_t002_t012_3225.py`` scans the client source and
# fails when an attribute is in neither set, or an exempt entry is stale.
_T012_LIVE_NON_EVENT_ATTRIBUTES = frozenset({"dj-model", "dj-upload", "dj-upload-drop"})
_T012_EXEMPT_ATTRIBUTES = frozenset(
    {
        # The root markers themselves, and server-stamped or root-level markers.
        "dj-root",
        "dj-view",
        "dj-liveview-root",
        "dj-lazy",
        "dj-id",
        "dj-key",
        "dj-sticky-root",
        "dj-sticky-slot",
        "dj-sticky-view",
        # Page-level behaviour that is valid in a layout outside any root
        # (T010/T016 cover navigation separately).
        "dj-navigate",
        "dj-patch",
        "dj-patch-reload",
        "dj-prefetch",
        "dj-cloak",
        "dj-offline-hide",
        "dj-track-static",
        "dj-view-transitions",
        "dj-loading",
        # Client-only behaviour that sends no server event. A hook mounts
        # page-wide without a connection (14-init.ts calls mountHooks() on the
        # document); only its pushEvent needs the socket. dj-update and
        # dj-stream-mode shape patches, and a page without patches is merely
        # static, not broken.
        "dj-hook",
        # A widget's JSON props, read by the DjustWidget hook (no server event).
        "dj-hook-value-props",
        "dj-update",
        "dj-stream",
        "dj-stream-mode",
        "dj-audio",
        "dj-copy",
        "dj-copy-class",
        "dj-copy-feedback",
        "dj-dialog",
        # Written by {% modal native=True %} when its close control is off: a
        # marker the client reads, not an event binding (#4134).
        "dj-dialog-no-close",
        "dj-flip",
        "dj-remove",
        "dj-remove-duration",
        "dj-transition",
        # A lazy-chunk selector (#4320); a display marker, not an event binding.
        "dj-transition-group",
        "dj-scroll-into-view",
        "dj-sticky-scroll",
        "dj-ignore-attrs",
        "dj-force-value",
        "dj-virtual",
        "dj-virtual-key-attr",
        "dj-viewport",
        # Modifiers of a trigger directive; they do not appear on their own.
        "dj-confirm",
        "dj-debounce",
        "dj-throttle",
        "dj-disable-with",
        "dj-form-pending",
        "dj-lock",
        "dj-no-recover",
        "dj-no-submit",
        "dj-offline-queue",
        "dj-paste-suppress",
        "dj-poll-interval",
        "dj-shortcut-in-input",
        "dj-target",
        "dj-trigger-action",
        "dj-mutation-attr",
        "dj-mutation-debounce",
        # An argument of the trigger on the same element (#4186): the combobox
        # reads its option's dj-value-value to match the hidden input; it sends
        # nothing on its own.
        "dj-value-value",
    }
)
# A trigger attribute, optionally with ``.modifier`` suffixes (``dj-model.lazy``,
# ``dj-keydown.enter``), followed by ``=``; plus the open ``dj-window-*`` /
# ``dj-document-*`` families. The name boundaries keep ``dj-click-away`` from
# reading as ``dj-click`` and ``data-dj-click`` from matching at all.
#
# Built on first use rather than at import: ``djust._internal.render.template_bindings`` is not
# in the ``django.setup()`` import footprint (test_lazy_package_init_2559.py).


@lru_cache(maxsize=None)
def _t012_trigger_attributes() -> frozenset:
    from djust._internal.render.template_bindings import DIRECTIVES

    return frozenset(DIRECTIVES) | _T012_LIVE_NON_EVENT_ATTRIBUTES


@lru_cache(maxsize=None)
def _dj_event_directives_re() -> "re.Pattern[str]":
    names = sorted(_t012_trigger_attributes(), key=len, reverse=True)
    return re.compile(
        r"(?<![\w-])(?:%s|dj-(?:window|document)-[a-z]+)(?![\w-])(?:\.[\w.-]*)?\s*="
        % "|".join(re.escape(n) for n in names)
    )


# Component templates render inside the parent view's root, so T012 skips
# them: an element carrying the legacy ``dj-component`` attribute, or
# ``data-component-id`` — the attribute a component's root carries, which the
# client reads to route events (08-event-parsing.ts, 11-event-handler.ts).
# Matched as real attributes of parsed elements (``_page_markup``), not text.
_T012_COMPONENT_ATTRIBUTES = ("dj-component", "data-component-id")
_INCLUDE_NAME_RE = re.compile(r"""\{%\s*include\s+["']([^"']+)["']""")
_LIVE_RENDER_VIEW_RE = re.compile(r"""\{%\s*live_render\s+["']([\w.]+)["']""")


def _embedded_view_templates(source: str) -> set:
    """``template_name`` of each view a ``{% live_render "dotted.View" %}`` embeds.

    Such a view's template renders inside the wrapper the tag emits (which
    carries ``dj-view``), so it needs no root of its own. A path that does not
    import is skipped; T013/T018 report bad ``live_render`` paths.
    """
    from django.utils.module_loading import import_string

    names = set()
    for path in _LIVE_RENDER_VIEW_RE.findall(source):
        try:
            view = import_string(path)
        except Exception as exc:  # noqa: BLE001 -- an unimportable path embeds nothing
            logger.debug("T012: cannot import live_render view %s (%s)", path, type(exc).__name__)
            continue
        name = getattr(view, "template_name", None)
        if isinstance(name, str):
            names.add(name)
    return names


def _included_elsewhere(real: str, real_dirs: list, included_by: dict) -> bool:
    """Whether another template ``{% include %}``s (or live_renders) this one.

    ``real`` is the template's realpath; ``real_dirs`` the template dirs'.
    """
    if not included_by:
        return False
    return any(
        includer != real
        for base in real_dirs
        if real.startswith(base + os.sep)
        for includer in included_by.get(os.path.relpath(real, base).replace(os.sep, "/"), ())
    )


class _PageMarkup:
    """The attribute names a template renders, for T002 and T012 (#3225).

    ``own`` holds the attribute names of the template's own elements and of
    the constant ``{% include %}``s it reaches; for a ``{% extends %}`` child,
    only its blocks. ``page`` holds the whole page's, parents followed.
    ``resolved`` is False when the template extends a parent this scan could
    not follow; both checks then skip it, since its root may be in that
    parent. Only real attributes of parsed elements count, never text.
    """

    def __init__(self, resolved: bool, own: frozenset, page: frozenset) -> None:
        self.resolved = resolved
        self.own = own
        self.page = page

    @staticmethod
    def has(names: frozenset, *wanted: str) -> bool:
        return any(name in names for name in wanted)


def _attribute_names(flat: Any) -> frozenset:
    from djust._internal.render.template_bindings import _Markup

    text = "".join(flat.text)
    parser = _Markup(text)
    parser.feed(text)
    parser.close()
    return frozenset(name for element in parser.elements for name, _ in element.attrs)


class _EmptyBlock:
    """Stands in for a block a child overrides, when flattening its parent."""

    nodelist: list = []


_EMPTY_BLOCK = _EmptyBlock()


class _T012Scan:
    """One check run's template cache for T002/T012 (#3238 review).

    Every template is loaded, flattened and parsed at most once per run: a
    loaded template is kept by name, and an included template is reduced to
    the attribute names it renders (its own and, recursively, its includes').
    Without this a project whose pages share a base and partials re-flattened
    them for every page, which took seconds on each ``runserver`` reload.
    """

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self._templates: dict = {}
        self._summaries: dict = {}
        self._parents: dict[tuple, tuple[bool, frozenset]] = {}
        #: How often each name was loaded from the engine (pinned by a test).
        self.loads: dict = {}

    def load(self, name: str) -> Any:
        if self.engine is None:
            return None
        if name not in self._templates:
            self.loads[name] = self.loads.get(name, 0) + 1
            try:
                self._templates[name] = self.engine.get_template(name)
            except Exception as exc:  # noqa: BLE001 -- an unloadable template renders nothing we can see
                logger.debug("T002/T012: cannot load %s (%s)", name, type(exc).__name__)
                self._templates[name] = None
        return self._templates[name]

    def included(self, names: list) -> frozenset:
        """Attribute names the given included templates render."""
        found: frozenset = frozenset()
        for name in names:
            if name not in self._summaries:
                self._summaries[name] = frozenset()  # an include cycle adds nothing
                template = self.load(name)
                if template is not None:
                    flattener = self.flattener()
                    flattener.template(template, "", {}, 1)
                    self._summaries[name] = _attribute_names(flattener.flat) | self.included(
                        flattener.includes
                    )
            found |= self._summaries[name]
        return found

    def parent(self, name: str, overridden: frozenset) -> tuple[bool, frozenset]:
        """``(resolved, attribute names)`` a parent adds around a child's blocks.

        The child's own blocks are parsed separately; here they are empty, so
        the result depends only on the parent and which blocks the child
        overrides, and is shared by every child with the same pair.
        """
        key = (name, overridden)
        if key not in self._parents:
            template = self.load(name)
            if template is None:
                self._parents[key] = (False, frozenset())
            else:
                flattener = self.flattener()
                flattener.template(template, "", dict.fromkeys(overridden, _EMPTY_BLOCK), 1)
                self._parents[key] = (
                    # Include loads are recorded, not flattened: every gap here
                    # is an ancestor that could not be followed.
                    not flattener.flat.gaps,
                    _attribute_names(flattener.flat) | self.included(flattener.includes),
                )
        return self._parents[key]

    def flattener(self) -> Any:
        from djust._internal.render.template_bindings import OPAQUE, Gap, _Flat, _Flattener

        scan = self

        class _Recording(_Flattener):
            """Flattens a template, recording constant includes instead of inlining them."""

            def __init__(self) -> None:
                super().__init__(scan.engine, _Flat())
                self.includes: list = []

            def load(self, name: str, file: str, line: int) -> Any:
                template = scan.load(name)
                if template is None:
                    self.flat.gaps.append(Gap(file, line, "cannot load %r" % name))
                return template

            def include(self, node: Any, file: str, line: int, depth: int) -> None:
                expression = node.template
                name = getattr(expression, "var", None)
                if isinstance(name, str) and not expression.filters:
                    self.includes.append(name)
                self.flat.emit(OPAQUE)

        return _Recording()


_CONSTANT_TAG_ARG_RE = re.compile(r"""^\w+\s+["']([^"']+)["']""")


def _page_markup(content: str, scan: _T012Scan) -> _PageMarkup:
    """Parse a template into attribute names, following extends and includes.

    The template itself is lexed, not compiled: its text is kept, every tag is
    a boundary, and its constant ``{% include %}`` / ``{% extends %}`` names
    are read from the tags. Those templates are loaded through ``scan``, which
    compiles and parses each one once per run.
    """
    from django.template.base import Lexer, TokenType

    from djust._internal.render.template_bindings import BRANCH, OPAQUE, VALUE, _Flat

    flat = _Flat()
    includes: list = []
    blocks: set = set()
    extends = False
    parent: Optional[str] = None
    skip_until: Optional[str] = None
    for token in Lexer(content).tokenize():
        contents = token.contents.strip()
        if skip_until is not None:
            if token.token_type == TokenType.BLOCK and contents == skip_until:
                skip_until = None
            continue
        if token.token_type == TokenType.TEXT:
            flat.emit(token.contents)
        elif token.token_type == TokenType.VAR:
            flat.emit(VALUE)
        elif token.token_type == TokenType.BLOCK:
            bits = contents.split()
            tag = bits[0] if bits else ""
            constant = _CONSTANT_TAG_ARG_RE.match(contents)
            if tag == "comment":
                skip_until = "endcomment"
            elif tag == "extends":
                extends = True
                parent = constant.group(1) if constant and len(bits) == 2 else None
            elif tag == "block" and len(bits) > 1:
                blocks.add(bits[1])
                flat.emit(BRANCH)
            elif tag == "include":
                if constant:
                    includes.append(constant.group(1))
                flat.emit(OPAQUE)
            else:
                flat.emit(BRANCH)
    own = _attribute_names(flat) | scan.included(includes)
    if not extends:
        return _PageMarkup(True, own, own)
    if parent is None or scan.engine is None:
        return _PageMarkup(False, own, own)  # {% extends variable %}, or nothing to load it
    resolved, around = scan.parent(parent, frozenset(blocks))
    return _PageMarkup(resolved, own, own | around)


class _LazyPage:
    """Parse a template at most once, and only when T002/T012 need it."""

    def __init__(self, content: str, scan: _T012Scan) -> None:
        self._content = content
        self._scan = scan
        self._markup: Optional[_PageMarkup] = None

    def __call__(self) -> _PageMarkup:
        if self._markup is None:
            self._markup = _page_markup(self._content, self._scan)
        return self._markup


def _is_t012_trigger(attribute: str) -> bool:
    name = attribute.split(".", 1)[0]
    return name in _t012_trigger_attributes() or bool(
        re.fullmatch(r"dj-(?:window|document)-[a-z]+", name)
    )


# T016 (#1733) — dj-navigate directive. Used to warn when SPA navigation is
# requested but the URLconf-derived route map is empty (so dj-navigate would
# silently full-reload instead of navigating over the WebSocket).
_DJ_NAVIGATE_RE = re.compile(r"dj-navigate\s*=")
# #1096 — opt-out marker for fragment templates that are intentionally
# {% include %}d from a parent LiveView root. Fragment authors annotate
# the file with `{# djust:partial #}` (case-insensitive, optional surrounding
# whitespace) to silence T012 without introducing a global suppression.
_DJ_PARTIAL_MARKER_RE = re.compile(r"\{#\s*djust\s*:\s*partial\s*#\}", re.IGNORECASE)
_DEPRECATED_DATA_DJ_ID_RE = re.compile(r"""data-dj-id\s*=\s*["'][^"']*["']""")
# A090 — scanner for {% djust_markdown %} (v0.7.0). Fires info-level once
# per project when the tag is detected, confirming the Rust-side safe
# renderer is in use (raw HTML escaped, provisional-line splitter active).
_DJ_MARKDOWN_TAG_RE = re.compile(r"\{%\s*djust_markdown\b")
_LIVE_RENDER_LAZY_TRUTHY_RE = re.compile(
    r"""\blazy\s*=\s*(?:True|"[^"]+"|'[^']+'|[A-Za-z_]\w*|\{[^}]*\})"""
)
_LIVE_RENDER_LAZY_FALSY_RE = re.compile(r"""\blazy\s*=\s*(?:False|"\s*"|'\s*'|0)\b""")

# T017 (#1837) — `dj-view` / `dj-root` placed on an HTML table-section element.
# Such a view renders to SILENT GARBAGE: html5ever foster-parents the table
# elements out of the tree at render time, so
# `<tbody dj-view="…">{% for %}<tr>…{% endfor %}</tbody>` renders as
# `<html><head></head><body>text</body></html>` (all rows dropped) with NO
# error. The fix is to put the root attribute on a wrapping element (the
# `<table>` or a surrounding `<div>`).
#
# Detection: match an OPENING table-section tag that carries `dj-view=` or
# `dj-root=` ON THE SAME TAG. The `[^>]*` attribute span stops at the tag's
# own `>` (opening tags can't contain a literal `>` in attributes), so the
# attribute must be on the table-section tag itself — `<div dj-view><table>
# <tbody>…` does NOT match because the `dj-view` is on the `<div>`, not on
# any table-section opening tag. The `\b` word-boundary after the tag name
# rejects `<tablefoo` / `<trx`. Attribute order/whitespace is tolerated:
# both `<tbody dj-view=…>` and `<tbody class="x" dj-root>` match.
#
# `col` / `colgroup` are matched too — they're self-closing-ish but the same
# `<col …>` opening-tag shape applies. We list the alternatives longest-first
# (`colgroup` before `col`, `tfoot`/`thead` before `td`/`th`/`tr`) so the
# alternation prefers the longer name; the trailing `(?![\w-])` boundary
# makes ordering immaterial but the explicit order keeps the intent clear.
_DJ_TABLE_SECTION_ROOT_RE = re.compile(
    r"<(tbody|thead|tfoot|colgroup|caption|col|tr|td|th)(?![\w-])"
    r"[^>]*?(?<=\s)(dj-view|dj-root)(?=[\s=>/])",
    re.IGNORECASE,
)

# T025 (#3302) -- `dj-view` / `dj-root` on `<html>` or `<head>`. Neither can be
# a root (the VDOM starts at `<body>`), so djust ignores it: the server render
# is unchanged, the client mounts nothing, and the page stays a plain HTTP page.
# `<body>` itself IS a supported root (#3302): its children are the page's
# top-level siblings. Same
# same-tag scoping as T017 above, found by a scanner rather than one regexp:
# quoted values and Django `{% %}` / `{{ }}` units are walked whole, so a `>`
# inside `data-x="a>b"` or `{% if a > b %}` does not end the tag early and text
# inside a value (`title="dj-root"`) is never read as an attribute, and every
# step moves forward, so unterminated input costs one pass (a regexp with
# nested lazy quantifiers took tens of seconds on 20k unterminated tags). The
# `(?![\w-])` after the tag name rejects `<header>` (`<head` is its prefix).
_DOCUMENT_TAG_RE = re.compile(r"<(html|head)(?![\w-])", re.IGNORECASE)
# Preceded by whitespace or the `}` ending a template tag
# (`<body {% if x %}dj-root{% endif %}>`), followed by a value, whitespace, the
# tag end or the `{` opening one.
_DOCUMENT_ROOT_ATTR_RE = re.compile(r"(?<=[\s}])(dj-view|dj-root)(?=[\s=>/{])", re.IGNORECASE)

# What T025 must not read: an HTML comment (to its `-->` or `--!>`, or to the
# end of the file when unterminated, as browsers do) and the body of a
# `<script>`, which can hold a `"<body dj-root>"` string literal. Only the
# body is blanked, so the tags themselves stay.
_HTML_OPENER_RE = re.compile(r"<!--|<script(?![\w-])", re.IGNORECASE)
_COMMENT_CLOSE_RE = re.compile(r"--!?>")
# A browser ends a script at ``</script`` followed by whitespace, ``/`` or ``>``
# (so ``</script\t\n bar>`` ends it and ``</scriptx>`` does not).
_SCRIPT_CLOSE_RE = re.compile(r"</script(?=[\s/>])", re.IGNORECASE)


def _blank(text: str) -> str:
    return "".join(ch if ch in "\n\r" else " " for ch in text)


def _blank_html_comments_and_scripts(text: str) -> str:
    """Blank HTML comments and ``<script>`` bodies, keeping line breaks.

    One forward pass: a search that fails once cannot succeed later, so an
    unterminated ``<script>`` is remembered instead of re-searched.
    """
    pieces: list[str] = []
    done = 0
    position = 0
    no_script_close = False
    while True:
        opener = _HTML_OPENER_RE.search(text, position)
        if opener is None:
            break
        if opener.group(0) == "<!--":
            closer = _COMMENT_CLOSE_RE.search(text, opener.end())
            end = closer.end() if closer else len(text)
            pieces.append(text[done : opener.start()])
            pieces.append(_blank(text[opener.start() : end]))
            done = position = end
            continue
        if no_script_close:
            position = opener.end()
            continue
        tag_end = text.find(">", opener.end())
        if tag_end == -1:
            break  # no `>` anywhere after: no further tag can complete
        body_start = tag_end + 1
        closer = _SCRIPT_CLOSE_RE.search(text, body_start)
        if closer is None:
            no_script_close = True
            position = body_start
            continue
        pieces.append(text[done:body_start])
        pieces.append(_blank(text[body_start : closer.start()]))
        done = closer.start()
        position = closer.end()
    if not pieces:
        return text
    pieces.append(text[done:])
    return "".join(pieces)


def _document_root_scan_text(content: str) -> str:
    """``content`` with verbatim regions, HTML comments and script bodies blanked.

    Line breaks survive, so a match's line number is the template's.
    """
    text = _strip_verbatim_blocks(content)
    if "<!--" not in text and "<script" not in text.lower():
        return text
    return _blank_html_comments_and_scripts(text)


def _find_document_roots(text: str) -> list[tuple[int, str, str]]:
    """``(offset of the tag, tag name, attribute)`` for each ``dj-view`` /
    ``dj-root`` on an ``<html>`` or ``<head>`` tag of ``text``."""
    found: list[tuple[int, str, str]] = []
    position = 0
    while True:
        tag = _DOCUMENT_TAG_RE.search(text, position)
        if tag is None:
            return found
        outside: list[str] = []
        i = tag.end()
        end = None
        while i < len(text):
            ch = text[i]
            if ch == ">":
                end = i
                break
            if ch in "\"'":
                close = text.find(ch, i + 1)
                if close == -1:
                    return found  # an unterminated quote swallows the rest
                outside.append(_blank(text[i : close + 1]))
                i = close + 1
                continue
            if ch == "{" and text.startswith(("{%", "{{"), i):
                closer = "%}" if text[i + 1] == "%" else "}}"
                line_end = text.find("\n", i)
                close = text.find(closer, i + 2, len(text) if line_end == -1 else line_end)
                if close != -1:
                    outside.append(_blank(text[i : close + 1]) + "}")
                    i = close + 2
                    continue
            outside.append(ch)
            i += 1
        if end is None:
            return found
        attr = _DOCUMENT_ROOT_ATTR_RE.search("".join(outside) + ">")
        if attr is not None:
            found.append((tag.start(), tag.group(1).lower(), attr.group(1).lower()))
        position = end + 1


@register("djust")
def check_templates(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """Regex-scan template files for common issues."""
    errors: list[CheckMessage] = []
    tpl_dirs = _get_template_dirs()
    if not tpl_dirs:
        return errors

    # A090 — project-wide counter for {% djust_markdown %} usage (v0.7.0).
    # We emit a single info-level check after the per-file loop when at
    # least one template uses the tag, so developers get explicit
    # confirmation the Rust-side safe renderer is active.
    djust_markdown_hits: list[tuple[str, int]] = []

    # T016 (#1733) — tally dj-navigate occurrences across templates. The
    # actual Warning is emitted once per project after the loop, gated on the
    # URLconf-derived route map being empty (no LiveView routes → dj-navigate
    # silently full-reloads).
    dj_navigate_hits: list[tuple[str, int]] = []

    # T012 (#3225) — a partial ``{% include %}``d by another template renders
    # inside the includer's root, and the includer is checked with it inlined.
    # A view ``{% live_render %}`` embeds renders inside the tag's wrapper.
    # An include inside a comment renders nothing, and a template that
    # includes itself is still checked on its own.
    included_by: dict = {}
    sources: dict = {}
    for filepath in _iter_template_files(tpl_dirs):
        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as fh:
                sources[filepath] = fh.read()
        except OSError:
            continue
        source = _blank_template_comments(sources[filepath])
        if "include" in source or "live_render" in source:
            for name in set(_INCLUDE_NAME_RE.findall(source)) | _embedded_view_templates(source):
                included_by.setdefault(name, set()).add(os.path.realpath(filepath))
    # A function component's template (``@component(template_name=...)``)
    # renders inside the page that ``{% call %}``s it (#4121).
    from djust.components.function_component import component_template_names

    for name in component_template_names():
        included_by.setdefault(name, set()).add("<component %s>" % name)
    # So does an island's (``@island(...)``), inside the page of its view.
    from djust.islands import template_names as island_template_names

    for name in island_template_names():
        included_by.setdefault(name, set()).add("<island %s>" % name)
    from djust._internal.render.template_bindings import django_engine

    try:
        engine = django_engine()
    except Exception as exc:  # noqa: BLE001 -- no engine: templates are scanned as tokens
        logger.debug("T002/T012: no Django template engine (%s)", type(exc).__name__)
        engine = None
    scan = _T012Scan(engine)
    real_dirs = [os.path.realpath(d) for d in tpl_dirs]

    for filepath, raw_content in sources.items():
        # Comments render nothing: scan the page without them (#3283), but read
        # pragmas that live in comments from ``raw_content``.
        content = _blank_template_comments(raw_content)
        relpath = os.path.relpath(filepath)

        # What T001, T004, T005 and T013 read: a page that shows djust markup inside
        # ``{% verbatim %}`` does not use it.
        live_content = _strip_verbatim_blocks(content)

        # T001 -- deprecated @click/@input syntax. In a template with an Alpine.js component,
        # ``@click`` is Alpine's.
        _line_counter = LineCounter(content)
        for match in (
            ()
            if _ALPINE_COMPONENT_RE.search(live_content)
            else _DEPRECATED_ATTR_RE.finditer(live_content)
        ):
            lineno = _line_counter.line_at(match.start())
            old_attr = match.group(0).rstrip("=")
            new_attr = old_attr.replace("@", "dj-")
            errors.append(
                DjustWarning(
                    "%s:%d -- deprecated '%s' syntax." % (relpath, lineno, old_attr),
                    hint="Use '%s' instead of '%s'." % (new_attr, old_attr),
                    id="djust.T001",
                    fix_hint=(
                        "Replace `%s=` with `%s=` at line %d in `%s`."
                        % (old_attr, new_attr, lineno, relpath)
                    ),
                    file_path=filepath,
                    line_number=lineno,
                )
            )

        # S007 (#1821) -- `{{ <expr>.client_name|safe }}` stored-XSS.
        # An upload entry's `client_name` is the attacker-controlled original
        # filename, stored without sanitisation; `|safe` disables Django's
        # auto-escaping, so a `<script>`-bearing filename renders as live HTML.
        # WARNING (not Error): a pre-sanitised value is a legitimate, if rare,
        # use case. Honours DJUST_CONFIG['suppress_checks'] (mirrors T004/S004).
        if not _is_check_suppressed("djust.S007"):
            _line_counter = LineCounter(content)
            for match in _CLIENT_NAME_SAFE_RE.finditer(content):
                lineno = _line_counter.line_at(match.start())
                errors.append(
                    DjustWarning(
                        "%s:%d -- potentially unsafe rendering of client-supplied "
                        "filename. `client_name` is user-controlled — using `|safe` "
                        "bypasses XSS protection." % (relpath, lineno),
                        hint=(
                            "Use auto-escaping (remove `|safe`) or explicitly "
                            "sanitize with django.utils.html.escape() first. "
                            "Suppress with DJUST_CONFIG = {'suppress_checks': "
                            "['S007']} if the value is pre-sanitised."
                        ),
                        id="djust.S007",
                        fix_hint=(
                            "Remove the `|safe` filter from `client_name` at "
                            "line %d in `%s` (auto-escaping is the safe default)."
                            % (lineno, relpath)
                        ),
                        file_path=filepath,
                        line_number=lineno,
                    )
                )

        # T002 -- template declares dj-view but no dj-root (informational).
        # Since PR #297, dj-root is auto-inferred from dj-view on both client
        # (autoStampRootAttributes) and server (template.py fallback), so the
        # page still connects. #3225: that is the ONLY case T002 covers. A
        # template with dj-* directives and neither attribute never connects;
        # T012 warns about it, and T002 must not call it "OK".
        # T002 and T012 read the same parsed page (``_page_markup``): real
        # attributes, the parent of an ``{% extends %}`` followed, and a child
        # whose parent cannot be followed skipped by both.
        has_djust_view = _DJ_VIEW_RE.search(content)
        has_djust_root = _DJ_ROOT_RE.search(content)
        page = _LazyPage(content, scan)

        # #3302: a root on <html>/<head> is T025's warning, never T002's "the
        # page still connects": the WebSocket mount drops the page's content.
        if (
            has_djust_view
            and not _is_check_suppressed("djust.T002")
            and not _find_document_roots(_document_root_scan_text(content))
        ):
            markup = page()
            if (
                markup.resolved
                and markup.has(markup.own, "dj-view")
                and not markup.has(markup.page, "dj-root")
            ):
                errors.append(
                    DjustInfo(
                        "%s -- template declares dj-view but no dj-root. A root inside "
                        "<body> (or on <body> itself) still connects: djust infers dj-root "
                        "from dj-view." % relpath,
                        hint=(
                            "Write dj-root on the root element instead: <div dj-root>. "
                            "djust stamps dj-view onto it when it renders the page. "
                            "Suppress this check with DJUST_CONFIG = {'suppress_checks': ['T002']}."
                        ),
                        id="djust.T002",
                        file_path=filepath,
                    )
                )

        # T003 -- wrapper_template uses {% include %} instead of {{ liveview_content|safe }}
        # Only check files that look like wrapper templates
        if _INCLUDE_RE.search(content) and not _LIVEVIEW_CONTENT_RE.search(content):
            # Only flag if file appears to be a wrapper (has a block named "content" or similar)
            if re.search(r"\{%\s*block\s+(content|body|main)\s*%\}", content):
                # Check if any {% include %} path mentions liveview/live_view
                include_paths = re.findall(r'\{%\s*include\s+["\']([^"\']+)["\']', content)
                has_liveview_include = any(
                    re.search(r"liveview|live_view", path, re.IGNORECASE) for path in include_paths
                )
                has_noqa = "{# noqa: T003 #}" in raw_content or "{# noqa #}" in raw_content
                if has_liveview_include and not has_noqa:
                    errors.append(
                        DjustInfo(
                            "%s -- wrapper template may be using {%% include %%} instead of {{ liveview_content|safe }}."
                            % relpath,
                            hint="In wrapper templates, use {{ liveview_content|safe }} to render the LiveView.",
                            id="djust.T003",
                            fix_hint=(
                                "Replace `{%% include ... %%}` with "
                                "`{{ liveview_content|safe }}` in `%s`." % relpath
                            ),
                            file_path=filepath,
                        )
                    )

        # T004 -- document.addEventListener('djust:...') should be window
        # (#1809) — except for the djust: events djust itself dispatches on
        # `document` (navigate-*, hvr-*, layout-changed, ws-reconnected),
        # where `document` is CORRECT. Also honor
        # suppress_checks (mirrors T002/C013).
        if not _is_check_suppressed("djust.T004"):
            _line_counter = LineCounter(content)
            for match in _DOC_DJUST_EVENT_RE.finditer(live_content):
                event_name = match.group(1)
                if event_name in _DOC_DISPATCHED_DJUST_EVENTS:
                    continue
                lineno = _line_counter.line_at(match.start())
                errors.append(
                    DjustWarning(
                        "%s:%d -- document.addEventListener for djust: event." % (relpath, lineno),
                        hint=(
                            "djust custom events (djust:push_event, djust:navigate, etc.) "
                            "are dispatched on window, not document. "
                            "Change to: window.addEventListener('djust:...')"
                        ),
                        id="djust.T004",
                        fix_hint=(
                            "Replace `document.addEventListener` with "
                            "`window.addEventListener` at line %d in `%s`." % (lineno, relpath)
                        ),
                        file_path=filepath,
                        line_number=lineno,
                    )
                )

        # T005 -- dj-view and dj-root on different elements
        if has_djust_view and has_djust_root:
            _check_view_root_same_element(live_content, relpath, filepath, errors)

        # T010 -- dj-click used for navigation instead of dj-patch
        _check_click_for_navigation(content, relpath, filepath, errors)

        # T011 -- unsupported Django template tags (not implemented in Rust renderer)
        _check_unsupported_tags(content, relpath, filepath, errors, raw_content)

        # T012 -- template uses dj-* event directives but missing dj-root or dj-view (#3171)
        if (
            # Cheap text gate; an {% include %} may inline a partial's directives
            (_dj_event_directives_re().search(content) or _INCLUDE_RE.search(content))
            # #1096: partial-template opt-out marker
            and not _DJ_PARTIAL_MARKER_RE.search(raw_content)
            # A partial another template includes: checked inlined there
            and not _included_elsewhere(os.path.realpath(filepath), real_dirs, included_by)
            # Global suppression via DJUST_CONFIG['suppress_checks']
            and not _is_check_suppressed("djust.T012")
            # Real attributes of the template's own elements, not text: prose
            # in <code> or a <script> string is not a directive.
            and any(_is_t012_trigger(name) for name in page().own)
            and page().resolved
            and not page().has(page().page, "dj-root", "dj-view")
            # Component templates render inside the parent view's root
            and not page().has(page().own, *_T012_COMPONENT_ATTRIBUTES)
        ):
            errors.append(
                DjustWarning(
                    "%s -- template uses dj-* directives that need a connected LiveView "
                    "but has no dj-root or dj-view attribute, so the page never connects."
                    % relpath,
                    hint=(
                        "Add dj-root to the root element (e.g. <div dj-root>), "
                        "or this template won't be connected to a LiveView. "
                        "If this template is an intentional fragment included from "
                        "a parent LiveView root, add a `{# djust:partial #}` "
                        "comment to silence this check. For a @component's own "
                        "template, name it: @component(template_name=...). Or suppress globally "
                        "with DJUST_CONFIG = {'suppress_checks': ['T012']}."
                    ),
                    id="djust.T012",
                    file_path=filepath,
                )
            )

        # T013 -- dj-view with empty or invalid value
        _line_counter = LineCounter(content)
        for match in re.finditer(r'dj-view="([^"]*)"', live_content):
            value = match.group(1)
            # {{ ... }} is a valid dynamic injection pattern (base-template use case)
            # — the USER sets the variable (#395). But three names were taught by
            # djust's own docs for months as framework-provided and never were
            # (#2631): Django resolves them to string_if_invalid, the attribute
            # renders EMPTY, and the client refuses to mount with only a
            # console.warn. Flag exactly those; any other variable stays exempt.
            phantom = _PHANTOM_VIEW_VAR_RE.match(value)
            if phantom:
                lineno = _line_counter.line_at(match.start())
                errors.append(
                    DjustWarning(
                        '%s:%d -- dj-view="{{ %s }}" names a context variable djust '
                        'never provides; it renders as dj-view="" and the page cannot '
                        "mount." % (relpath, lineno, phantom.group(1)),
                        hint=(
                            "Put dj-root on the element and let djust stamp dj-view "
                            "server-side, or write the literal dotted path "
                            'dj-view="myapp.views.MyView". (#2631)'
                        ),
                        id="djust.T013",
                        file_path=filepath,
                        line_number=lineno,
                    )
                )
                continue
            if re.match(r"^\s*\{\{.*\}\}\s*$", value):
                continue
            if not value or "." not in value:
                lineno = _line_counter.line_at(match.start())
                errors.append(
                    DjustWarning(
                        "%s:%d -- dj-view has empty or invalid value '%s'."
                        % (relpath, lineno, value),
                        hint="dj-view should be a dotted Python path like 'myapp.views.MyView'.",
                        id="djust.T013",
                        file_path=filepath,
                        line_number=lineno,
                    )
                )

        # T014 -- deprecated data-dj-id attribute (renamed to dj-id in v1.0)
        _check_deprecated_data_dj_id(content, relpath, filepath, errors)

        # T030 -- dj-model inside a custom block tag's body (not writable)
        if not _is_check_suppressed("djust.T030"):
            _check_dj_model_in_custom_block_tag(
                content, relpath, filepath, errors, template_dirs=tpl_dirs
            )

        # T017 -- dj-view / dj-root on a table-section element (#1837)
        _check_table_section_root(content, relpath, filepath, errors)

        # T025 -- dj-view / dj-root on <html> or <head> (#3302)
        _check_document_element_root(content, relpath, filepath, errors)

        # A070 / A071 -- {% dj_activity %} name validation (v0.7.0).
        # A070 (Warning): tag with no name arg — renders a no-op wrapper
        # that never ties back to the server-side activity registry.
        # A071 (Error): two tags in one template share the same name — the
        # later registration silently overwrites the earlier one at render
        # time and all events route to the last-declared state.
        #
        # #1004 — strip {% verbatim %}...{% endverbatim %} regions before
        # the regex scan so literal `{% dj_activity %}` examples on docs /
        # marketing pages (which Django renders as-is, without parsing the
        # tag) don't false-positive. `_strip_verbatim_blocks` preserves
        # line numbers by replacing the body with whitespace.
        _activity_scan_source = _strip_verbatim_blocks(content)
        _seen_activity_names = {}  # type: ignore[var-annotated]
        _line_counter = LineCounter(content)
        for match in _DJ_ACTIVITY_TAG_RE.finditer(_activity_scan_source):
            args = match.group(1)
            lineno = _line_counter.line_at(match.start())
            name_match = _DJ_ACTIVITY_NAME_RE.match(args)
            # A name is "present" iff ANY of the three groups (double-quoted,
            # single-quoted, bare identifier / dotted path) matched.
            name_literal = None  # str when a string-literal name was given
            if name_match is not None:
                name_literal = name_match.group(1) or name_match.group(2)
                identifier_name = name_match.group(3)
            else:
                identifier_name = None
            if name_match is None or (not name_literal and not identifier_name):
                errors.append(
                    DjustWarning(
                        "%s:%d -- {%% dj_activity %%} is missing a 'name' argument."
                        % (relpath, lineno),
                        hint=(
                            "Every {% dj_activity %} block must have a non-empty name: "
                            '{% dj_activity "my-panel" visible=expr %}. Without a name, '
                            "the server-side ActivityMixin cannot route events or track "
                            "visibility for this region."
                        ),
                        id="djust.A070",
                        fix_hint=(
                            "Add a name argument to the {%% dj_activity %%} tag at line %d in `%s`, "
                            'e.g. `{%% dj_activity "panel-name" %%}`.' % (lineno, relpath)
                        ),
                        file_path=filepath,
                        line_number=lineno,
                    )
                )
                continue
            # Only string-literal names can be statically compared for
            # duplicate detection. Variable-name tags (bare identifiers)
            # resolve at render time — we can't know if two such tags
            # will produce the same name, so we skip A071 for them to
            # avoid false positives.
            if not name_literal:
                continue
            if name_literal in _seen_activity_names:
                first_line = _seen_activity_names[name_literal]
                errors.append(
                    DjustError(
                        "%s:%d -- duplicate {%% dj_activity %%} name %r (first declared at line %d)."
                        % (relpath, lineno, name_literal, first_line),
                        hint=(
                            "Activity names must be unique within one template. "
                            "Rename one of the blocks, or split the template if the "
                            "regions should be tracked independently."
                        ),
                        id="djust.A071",
                        fix_hint=(
                            "Rename one of the two `{%% dj_activity %r %%}` blocks in `%s`."
                            % (name_literal, relpath)
                        ),
                        file_path=filepath,
                        line_number=lineno,
                    )
                )
            else:
                _seen_activity_names[name_literal] = lineno

        # A075 — `{% live_render ... sticky=True lazy=True %}` collision scan
        # (v0.9.1, #1146). The two kwargs are mutually exclusive: sticky
        # preservation requires the slot to exist at mount-frame time so
        # the WS reattach can ``replaceWith`` the stashed subtree, while
        # lazy by definition defers slot rendering until after mount.
        # ``live_tags.live_render`` already raises TemplateSyntaxError at
        # tag-eval time; A075 promotes that runtime check to startup so
        # ``manage.py check`` flags the misuse before any request hits.
        #
        # Re-uses ``_strip_verbatim_blocks`` so docs/marketing pages that
        # show the anti-pattern as a literal example don't false-positive
        # (mirrors the A070/A071 / #1004 fix).
        if not _is_check_suppressed("djust.A075"):
            _live_render_scan_source = _strip_verbatim_blocks(content)
            _line_counter = LineCounter(content)
            for match in _LIVE_RENDER_TAG_RE.finditer(_live_render_scan_source):
                args = match.group(1)
                # Reject FALSY assignments first so e.g. ``sticky=False
                # lazy=True`` is silently accepted.
                sticky_falsy = bool(_LIVE_RENDER_STICKY_FALSY_RE.search(args))
                lazy_falsy = bool(_LIVE_RENDER_LAZY_FALSY_RE.search(args))
                sticky_truthy = (
                    bool(_LIVE_RENDER_STICKY_TRUTHY_RE.search(args)) and not sticky_falsy
                )
                lazy_truthy = bool(_LIVE_RENDER_LAZY_TRUTHY_RE.search(args)) and not lazy_falsy
                if sticky_truthy and lazy_truthy:
                    lineno = _line_counter.line_at(match.start())
                    errors.append(
                        DjustWarning(
                            "%s:%d -- {%% live_render %%} has both sticky=True and "
                            "lazy=True — these kwargs are mutually exclusive." % (relpath, lineno),
                            hint=(
                                "Sticky preservation requires the slot to exist at "
                                "mount-frame time so the WebSocket reattach can "
                                "replaceWith the stashed subtree. Lazy defers slot "
                                "rendering until after mount, so the stash-target "
                                "doesn't exist when reattach runs. Pick one. "
                                "Suppress with DJUST_CONFIG = "
                                "{'suppress_checks': ['A075']} if you have a "
                                "deliberate reason."
                            ),
                            id="djust.A075",
                            fix_hint=(
                                "Remove either `sticky=True` or `lazy=True` from "
                                "the {%% live_render %%} tag at line %d in `%s`."
                                % (lineno, relpath)
                            ),
                            file_path=filepath,
                            line_number=lineno,
                        )
                    )

        # A090 — tally {% djust_markdown %} occurrences (v0.7.0). The
        # actual Info-level check is emitted once per project after the
        # per-file loop (below).
        _line_counter = LineCounter(content)
        for match in _DJ_MARKDOWN_TAG_RE.finditer(content):
            lineno = _line_counter.line_at(match.start())
            djust_markdown_hits.append((relpath, lineno))

        # T016 — tally dj-navigate occurrences (#1733).
        _line_counter = LineCounter(content)
        for match in _DJ_NAVIGATE_RE.finditer(content):
            lineno = _line_counter.line_at(match.start())
            dj_navigate_hits.append((relpath, lineno))

    # T016 (#1733) — dj-navigate used but the URLconf-derived route map is
    # empty. Without LiveView routes in the route map, dj-navigate cannot
    # resolve a target view and silently falls back to a full page reload
    # instead of SPA-navigating over the WebSocket. Emitted once per project.
    if dj_navigate_hits and not _is_check_suppressed("djust.T016"):
        try:
            from djust.routing import build_route_map_from_urlconf

            derived_map = build_route_map_from_urlconf()
        except Exception:  # pragma: no cover - defensive; URLconf import errors
            # If the URLconf can't be resolved we can't make a claim about the
            # route map; stay silent rather than emit a misleading warning.
            derived_map = None
        if derived_map is not None and not derived_map:
            first_relpath, first_lineno = dj_navigate_hits[0]
            count = len(dj_navigate_hits)
            errors.append(
                DjustWarning(
                    "dj-navigate is used in %d location(s) (first: %s:%d) but no "
                    "LiveView routes were found in the URLconf, so the client "
                    "route map is empty — dj-navigate will silently full-reload "
                    "instead of navigating over the WebSocket."
                    % (count, first_relpath, first_lineno),
                    hint=(
                        "dj-navigate needs LiveView routes in the URLconf; none "
                        "were found. Ensure your views subclass djust.LiveView "
                        "and are wired into urlpatterns (e.g. "
                        "path('dashboard/', DashboardView.as_view())). "
                        "Suppress this check with "
                        "DJUST_CONFIG = {'suppress_checks': ['T016']}."
                    ),
                    id="djust.T016",
                    fix_hint=(
                        "dj-navigate needs LiveView routes in the URLconf; none "
                        "were found — ensure your views subclass djust.LiveView "
                        "and are in urlpatterns."
                    ),
                )
            )

    if djust_markdown_hits and not _is_check_suppressed("djust.A090"):
        first_relpath, first_lineno = djust_markdown_hits[0]
        count = len(djust_markdown_hits)
        errors.append(
            DjustInfo(
                "{%% djust_markdown %%} is used in %d location(s) (first: %s:%d) — "
                "djust is rendering Markdown server-side via the Rust pulldown-cmark "
                "backend with safe-by-default escaping "
                "(ENABLE_HTML never set, javascript: URLs neutralised, 10 MiB input cap)."
                % (count, first_relpath, first_lineno),
                hint=(
                    "This is informational. Suppress with "
                    "DJUST_CONFIG = {'suppress_checks': ['A090']} if you don't "
                    "want this notice. See the Streaming Markdown guide for "
                    "details: docs/website/guides/streaming-markdown.md."
                ),
                id="djust.A090",
            )
        )

    return errors


# T018 (#2824) -- undefined template variable references. An undefined
# `{{ variable }}` (or `{% if variable %}` / `{% for x in variable %}` head)
# renders as empty string with NO error and NO warning — a typo'd or
# never-set context name is invisible to both the test suite and
# `manage.py djust_check`. This check compares each LiveView's template
# variable references against its statically-determinable context (public
# class attributes, `self.x = ...` assignments in `mount()`/anywhere in the
# class body, literal `get_context_data()` dict keys, template-declared loop
# vars, and the framework/Django-injected names) and warns on names that
# resolve nowhere.
#
# Rather than re-implement the extraction (regex-over-`{{ }}`/`{% %}`,
# attribute-tail / filter-pipe stripping, loop-var tracking, the
# framework-injected-names allowlist), this delegates to the SAME helpers
# `manage.py djust_typecheck` already uses (`djust.management.commands.
# djust_typecheck`, shipped since v0.5.1 / #849) via the shared
# `_check_view_source()` extraction point (added in this PR, #2824) so the
# two entry points can never drift apart (#1646). `djust_typecheck` itself
# only covers `template_name`-based (file) templates; this check ALSO covers
# the inline `template = "..."` string form (the issue's own repro used
# inline `template`), which is the one gap `djust_typecheck` left.
#
# KNOWN LIMITATION (v1, intentional): templates using `{% extends %}` are
# SKIPPED entirely. A `{% block %}` override's variable references are
# template-inheritance context — a name may be legitimately supplied by the
# parent template's surrounding block scope, which this check has no way to
# see (it only reads the child template's own source). Rather than risk
# false positives on every `{% extends %}` page, v1 stays conservative and
# skips the whole template; this is the same trade-off the issue itself
# recommends ("an advisory check with a documented opt-out is safer than a
# hard error"). The skip is REPORTED (#2833): each run that skipped views
# emits one Info-level `djust.T018` message with the skipped count, so a
# "passed" result is falsifiable instead of silently meaning "examined
# nothing". Suppress project-wide with
# `DJUST_CONFIG = {'suppress_checks': ['T018']}`, or per-template/per-name
# with a `{# djust_typecheck: noqa #}` / `{# djust_typecheck: noqa name #}`
# comment (the same pragma `djust_typecheck` already honors — reused rather
# than inventing a second noqa convention for the same underlying check).
def _is_bare_super_get_context_data_call(node: ast.expr) -> bool:
    """True for ``super().get_context_data(...)`` / ``super(X, self).get_context_data(...)``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get_context_data"
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Name)
        and node.func.value.func.id == "super"
    )


def _get_context_data_reaches_base(cls: type) -> bool:
    """Whether the view's ``get_context_data()`` builds on the base context.

    The base context is what supplies declared ``state()`` fields (#4050). It
    is reached unless the most-derived user override only returns literal
    dicts that never splat ``super().get_context_data(...)``. Meant for the
    views ``_get_context_data_is_too_dynamic`` accepts; anything else counts
    as reaching it, so a check never reports a field it cannot prove missing.

    djust's own classes are read too: a user subclass of a shipped view whose
    ``get_context_data()`` builds a new dict (the admin views) gets no
    declared field. The walk stops at the base method itself.
    """
    from djust.mixins.context import ContextMixin

    base = ContextMixin.__dict__["get_context_data"]
    for klass in cls.__mro__:
        if klass is object:
            continue
        mod = getattr(klass, "__module__", "") or ""
        if mod.startswith("django.") or mod == "builtins":
            continue
        method = klass.__dict__.get("get_context_data")
        if method is None:
            continue
        if method is base:
            return True
        try:
            tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        except (OSError, TypeError, SyntaxError):
            return True
        for node in ast.walk(tree):
            if not isinstance(node, ast.Return) or node.value is None:
                continue
            value = node.value
            if _is_bare_super_get_context_data_call(value):
                return True
            if isinstance(value, ast.Dict) and any(
                key is None and _is_bare_super_get_context_data_call(item)
                for key, item in zip(value.keys, value.values)
            ):
                return True
            if not isinstance(value, ast.Dict):
                return True
        return False
    return True


_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _own_scope_nodes(func: ast.AST) -> list[ast.AST]:
    """Every node of ``func``'s body, not descending into a nested function,
    lambda or class: a helper's assignments are not the method's (#4224)."""
    nodes: list[ast.AST] = []
    stack = list(reversed(getattr(func, "body", [])))
    while stack:
        node = stack.pop()
        nodes.append(node)
        if isinstance(node, _NESTED_SCOPES):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return nodes


def _literal_str_keys(node: ast.Dict) -> set[str]:
    return {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}


def _override_context_keys(func: ast.AST) -> tuple[set[str], bool]:
    """``(keys, calls_super)`` for one ``get_context_data()`` override.

    See :func:`_override_context_analysis`; this is its first two results.
    """
    keys, calls_super, _contexts = _override_context_analysis(func)
    return keys, calls_super


def _override_context_analysis(func: ast.AST) -> tuple[set[str], bool, set[str]]:
    """``(keys, calls_super, contexts)`` for one ``get_context_data()`` override.

    Counts only what reaches the returned context (#4224): the string keys of a
    returned literal dict; ``super().get_context_data(name=...)`` keywords; and,
    for a local returned directly or spread into a returned literal
    (``return {**ctx, ...}``) and bound only to ``super().get_context_data(...)``
    or to a literal dict, the keys of that literal and every
    ``name["key"] = ...``, ``name.update(key=...)``, ``name.update({"key": ...})`` and
    ``name.setdefault("key", ...)`` on it (#4278). An unrelated local dict and a nested
    helper add nothing. ``contexts`` is the set of returned locals proven to be the context.
    """
    nodes = _own_scope_nodes(func)
    keys: set[str] = set()
    calls_super = False
    returned: set[str] = set()
    stores: dict[str, int] = {}
    bindings: dict[str, list[ast.expr]] = {}
    for node in nodes:
        if isinstance(node, ast.expr) and _is_bare_super_get_context_data_call(node):
            calls_super = True
            keys.update(kw.arg for kw in node.keywords if kw.arg)  # type: ignore[attr-defined]
        if isinstance(node, ast.Return):
            if isinstance(node.value, ast.Dict):
                keys |= _literal_str_keys(node.value)
                # ``return {**ctx, ...}``: a spread local is returned too.
                returned.update(
                    item.id
                    for key, item in zip(node.value.keys, node.value.values)
                    if key is None and isinstance(item, ast.Name)
                )
            elif isinstance(node.value, ast.Name):
                returned.add(node.value.id)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            stores[node.id] = stores.get(node.id, 0) + 1
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if isinstance(node.target, ast.Name):
                bindings.setdefault(node.target.id, []).append(node.value)
    # A returned name is the context only when every binding of it is a plain
    # ``name = super().get_context_data(...)`` or ``name = {...}``.
    contexts = {
        name
        for name in returned
        if bindings.get(name)
        and len(bindings[name]) == stores.get(name)
        and all(
            isinstance(value, ast.Dict) or _is_bare_super_get_context_data_call(value)
            for value in bindings[name]
        )
    }
    for name in contexts:
        for value in bindings[name]:
            if isinstance(value, ast.Dict):
                keys |= _literal_str_keys(value)
    for node in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in contexts
                    and isinstance(target.slice, ast.Constant)
                    and isinstance(target.slice.value, str)
                ):
                    keys.add(target.slice.value)
        elif isinstance(node, ast.Call):
            method = _context_method_call(node, contexts)
            if method == "update":
                keys.update(kw.arg for kw in node.keywords if kw.arg)
                if len(node.args) == 1 and isinstance(node.args[0], ast.Dict):
                    keys |= _literal_str_keys(node.args[0])
            elif method == "setdefault" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    keys.add(first.value)
    return keys, calls_super, contexts


def _context_method_call(node: ast.Call, contexts: set[str]) -> Optional[str]:
    """``update``/``setdefault``/... for ``ctx.update(...)`` on a context local, else None."""
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in contexts
    ):
        return func.attr
    return None


_CONTEXT_READ_METHODS = frozenset({"get", "items", "keys", "values"})


def _override_is_followable(func: ast.AST) -> bool:
    """Whether T027 can read every key one ``get_context_data()`` override supplies (#4278).

    Followable: every ``return`` is a literal dict, a bare ``super().get_context_data(...)``
    or a local proven to be the context (``ctx = super()...`` / a literal dict, see
    :func:`_override_context_analysis`), and that local is only used in forms the key
    reader understands: returned, spread into the returned literal, ``ctx["k"] = ...``
    with a constant string key, read (``ctx["k"]``, ``.get/.items/.keys/.values``),
    ``.update(k=...)`` / ``.update({"k": ...})`` and ``.setdefault("k", ...)``. Anything
    else (``helper(ctx)``, ``ctx.update(other)``, ``ctx[name] = ...``, ``ctx |= ...``)
    could add a key this check cannot see, so the override is not followable.
    """
    _keys, _calls_super, contexts = _override_context_analysis(func)
    nodes = _own_scope_nodes(func)
    allowed: set[int] = set()
    for node in nodes:
        if isinstance(node, ast.Return):
            value = node.value
            if value is None:
                continue
            if isinstance(value, ast.Dict):
                for key, item in zip(value.keys, value.values):
                    if key is None and isinstance(item, ast.Name) and item.id in contexts:
                        allowed.add(id(item))
            elif isinstance(value, ast.Name):
                if value.id not in contexts:
                    return False
                allowed.add(id(value))
            elif not _is_bare_super_get_context_data_call(value):
                return False
        elif isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Name) and node.value.id in contexts:
                if isinstance(node.ctx, ast.Load):
                    allowed.add(id(node.value))
                elif isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                    allowed.add(id(node.value))
        elif isinstance(node, ast.Call):
            method = _context_method_call(node, contexts)
            if method is None:
                continue
            receiver = node.func.value  # type: ignore[attr-defined]
            if method in _CONTEXT_READ_METHODS:
                allowed.add(id(receiver))
            elif method == "update":
                keywords_only = not node.args and all(kw.arg for kw in node.keywords)
                one_dict = (
                    len(node.args) == 1
                    and not node.keywords
                    and isinstance(node.args[0], ast.Dict)
                    and all(
                        isinstance(k, ast.Constant) and isinstance(k.value, str)
                        for k in node.args[0].keys
                    )
                )
                if keywords_only or one_dict:
                    allowed.add(id(receiver))
            elif method == "setdefault":
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    allowed.add(id(receiver))
    return all(
        id(node) in allowed
        for node in ast.walk(func)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in contexts
    )


def _get_context_data_chain_keys(cls: type) -> set[str]:
    """Names the view's ``get_context_data()`` chain supplies, following ``super()``.

    Walks the MRO from the most-derived override, djust's own classes
    included, and stops at the base method or at an override that does not
    call ``super().get_context_data(...)``. Each override contributes the
    string keys it writes into the context it returns, in the forms a shipped
    base uses (#4185, narrowed by #4224):

    - a literal ``return {"name": ...}``;
    - ``context["name"] = ...`` where ``context`` is bound to
      ``super().get_context_data(...)`` or a literal dict and is returned
      (``TtydTerminalView``) -- not an unrelated local dict, and nothing in
      a nested helper function;
    - ``super().get_context_data(name=...)`` keyword arguments, which the
      base context merges in (the ttyd docstring's subclass).

    Anything else adds nothing, so a name this cannot follow is still
    reported; ``_get_context_data_is_too_dynamic`` keeps user overrides to
    the literal and ``super()`` forms.
    """
    from djust.mixins.context import ContextMixin

    base = ContextMixin.__dict__["get_context_data"]
    keys: set[str] = set()
    for klass in cls.__mro__:
        if klass is object:
            continue
        mod = getattr(klass, "__module__", "") or ""
        if mod.startswith("django.") or mod == "builtins":
            continue
        method = klass.__dict__.get("get_context_data")
        if method is None:
            continue
        if method is base:
            break
        try:
            tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        except (OSError, TypeError, SyntaxError):
            break
        func = tree.body[0] if tree.body else None
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            break
        own, calls_super = _override_context_keys(func)
        keys |= own
        if not calls_super:
            break
    return keys


def _get_context_data_is_too_dynamic(cls: type) -> bool:
    """True if any user-code override of ``get_context_data()`` does more
    than return a literal dict or delegate straight to
    ``super().get_context_data(...)``.

    ``djust_typecheck``'s ``_extract_context_keys_from_ast`` only harvests
    keys from a LITERAL ``return {...}``; a common, entirely legitimate
    pattern -- ``context = super().get_context_data(**kwargs);
    context['extra'] = self.foo; return context`` -- adds a key
    (``extra``) that extraction can't see. Per the issue's caveat #7,
    T018 must never false-positive on such a view, so when
    ``get_context_data`` does anything this check can't statically follow,
    the WHOLE view is skipped (silently) rather than partially trusted.
    """
    return _context_data_overrides_too_dynamic(cls, followable=False)


def _t027_get_context_data_is_too_dynamic(cls: type) -> bool:
    """:func:`_get_context_data_is_too_dynamic` for T027 (#4278).

    T027 reads the keys a ``ctx = super().get_context_data(); ctx["k"] = ...;
    return ctx`` override adds (``_get_context_data_chain_keys``), so an override
    :func:`_override_is_followable` accepts is not too dynamic here. T018 harvests only
    literal-return keys and keeps the shared, stricter rule.
    """
    return _context_data_overrides_too_dynamic(cls, followable=True)


def _context_data_overrides_too_dynamic(cls: type, *, followable: bool) -> bool:
    for klass in cls.__mro__:
        if klass is object:
            continue
        mod = getattr(klass, "__module__", "") or ""
        if is_djust_module(mod) and ("test" not in mod and "example" not in mod):
            continue
        method = klass.__dict__.get("get_context_data")
        if method is None:
            continue
        try:
            src = inspect.getsource(method)
        except (OSError, TypeError):
            return True  # Can't introspect -- be conservative.
        try:
            tree = ast.parse(textwrap.dedent(src))
        except SyntaxError:
            return True
        if not tree.body or not isinstance(tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
            return True
        func = tree.body[0]
        if followable and _override_is_followable(func):
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Return) and node.value is not None:
                if isinstance(node.value, ast.Dict):
                    continue
                if _is_bare_super_get_context_data_call(node.value):
                    continue
                return True
    return False


def _static_template_source(cls: type) -> Optional[tuple[str, Optional[str], str]]:
    """``(source, template_name, path)`` for a view's own template, or None.

    Runtime precedence in ``TemplateMixin.get_template()``: inline
    ``template`` wins over ``template_name`` (``getattr`` already resolves the
    MRO). ``template_name`` is None for an inline template. A template that
    cannot be resolved statically (missing file, loader error) is None: other
    checks report a missing template.
    """
    template_attr = getattr(cls, "template", None)
    template_name_attr = getattr(cls, "template_name", None)
    if isinstance(template_attr, str) and template_attr:
        return template_attr, None, ""
    if isinstance(template_name_attr, str) and template_name_attr:
        try:
            from django.template.loader import get_template

            tpl = get_template(template_name_attr)
            origin = getattr(tpl, "origin", None)
            origin_name = getattr(origin, "name", None) if origin else None
            if origin_name:
                with open(origin_name, "r", encoding="utf-8", errors="replace") as fh:
                    return fh.read(), template_name_attr, origin_name
        except Exception:  # noqa: BLE001 — not resolvable statically: skip, never guess
            return None
    return None


def _is_application_view(cls: type) -> bool:
    """A view the project wrote: not shipped in djust, not marked ``abstract``."""
    module = getattr(cls, "__module__", "") or ""
    if is_djust_module(module):
        if "test" not in module and "example" not in module:
            return False
    return cls.__dict__.get("abstract") is not True


@register("djust")
def check_undefined_template_vars(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """T018: Warn on template variable references that resolve nowhere."""
    errors: list[CheckMessage] = []

    if _is_check_suppressed("djust.T018"):
        return errors

    try:
        from djust.live_view import LiveView
        from djust.management.commands.djust_typecheck import _check_view_source
    except ImportError:
        return errors

    # Same discovery union as check_liveviews (V0xx): __subclasses__() alone
    # misses a URL-routed view whose module nothing else has imported yet
    # (#1674) — walking the resolver imports every routed view module.
    discovered = set(_routed_liveview_classes()) | set(_walk_subclasses(LiveView))

    extends_skipped = 0

    for cls in sorted(
        discovered,
        key=lambda c: (getattr(c, "__module__", ""), getattr(c, "__qualname__", "")),
    ):
        module = getattr(cls, "__module__", "") or ""
        if is_djust_module(module):
            if "test" not in module and "example" not in module:
                continue

        # User-declared abstract base classes opt out (mirrors check_liveviews).
        if cls.__dict__.get("abstract") is True:
            continue

        # A get_context_data() this check can't statically follow means we
        # can't trust the "available names" set -- skip the whole view
        # rather than risk a false positive (issue caveat #7).
        if _get_context_data_is_too_dynamic(cls):
            continue

        loaded = _static_template_source(cls)
        if loaded is None:
            continue
        src, template_name, template_path = loaded

        # Known limitation (see module-level comment above): skip
        # `{% extends %}` templates entirely for v1 — `{% block %}`
        # overrides are template-inheritance context this check can't see.
        # The skip is REPORTED (#2833): a silent skip makes a "passed"
        # result unfalsifiable (indistinguishable from "examined everything
        # and found nothing").
        if "{% extends" in src or "{%extends" in src:
            extends_skipped += 1
            continue

        try:
            report = _check_view_source(cls, template_name, src)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning(
                "T018: failed to statically check template context for %s: %s",
                "%s.%s" % (cls.__module__, cls.__qualname__),
                e,
            )
            continue

        if not report or not report.get("missing"):
            continue

        cls_label = "%s.%s" % (cls.__module__, cls.__qualname__)
        if not template_path:
            try:
                template_path = inspect.getfile(cls)
            except (OSError, TypeError):
                template_path = ""

        for miss in report["missing"]:
            name = miss["name"]
            line = miss["line"]
            errors.append(
                DjustWarning(
                    "%s -- template references undefined variable '%s' at "
                    "line %d (%s) -- it resolves to nothing and renders as "
                    "empty string, with no error." % (cls_label, name, line, report["template"]),
                    hint=(
                        "'%s' is never set via a class attribute, a "
                        "`self.%s = ...` assignment, or a literal "
                        "`get_context_data()` return key on %s, and it isn't "
                        "one of the framework/Django-injected names "
                        "(csrf_token, request, user, messages, forloop, ...). "
                        "If this is a typo, fix it. If it's set dynamically "
                        "(a value `djust_typecheck`'s static AST walk can't "
                        "follow), silence with a "
                        "`{# djust_typecheck: noqa %s #}` template comment, "
                        "or suppress this check globally with "
                        "DJUST_CONFIG = {'suppress_checks': ['T018']}."
                        % (name, name, cls_label, name)
                    ),
                    id="djust.T018",
                    fix_hint=(
                        "Set `self.%s` in `%s.mount()` (or return it from "
                        "`get_context_data()`), or fix the typo at line %d "
                        "in the template for `%s`." % (name, cls_label, line, cls_label)
                    ),
                    file_path=template_path,
                    line_number=line if template_name else None,
                )
            )

    # Make the extends skip visible (#2833): a "passed" run that examined
    # nothing must be distinguishable from one that examined everything.
    # Count only — view names would duplicate what the WARNINGs already
    # label, and the count is the falsifiability signal the issue asks for.
    if extends_skipped:
        errors.append(
            DjustInfo(
                "T018: skipped %d view(s) whose template(s) use {%% extends %%} "
                "-- extends templates are not analysed in v1 (block-override "
                "context is inheritance-scoped)." % extends_skipped,
                hint=(
                    "`manage.py djust_typecheck` DOES analyse extends templates "
                    "for template_name-based views (same extraction helpers) -- "
                    "run it for inheritance-based coverage. Or suppress this "
                    "check with DJUST_CONFIG = {'suppress_checks': ['T018']}."
                ),
                id="djust.T018",
            )
        )

    return errors


_T005_VIEW_ATTR_RE = re.compile(r"(?<=\s)dj-view(?=[\s=>/])")
_T005_ROOT_ATTR_RE = re.compile(r"(?<=\s)dj-root(?=[\s=>/])")


def _check_view_root_same_element(
    content: str, relpath: str, filepath: str, errors: list[CheckMessage]
) -> None:
    """T005: Detect when dj-view and dj-root are on different elements."""
    # Use regex to find HTML tags and check if both attributes co-occur
    # Find all tags that have either attribute
    tag_re = re.compile(r"<[a-zA-Z][^>]*>", re.DOTALL)
    has_combined_tag = False
    has_view_only = False
    has_root_only = False
    view_only_lineno = None
    _line_counter = LineCounter(content)
    for match in tag_re.finditer(content):
        tag = match.group(0)
        # Attribute names, not substrings (#2892): ``dj-view-transitions`` /
        # ``dj-viewport-top`` are not ``dj-view``.
        tag_has_view = _T005_VIEW_ATTR_RE.search(tag) is not None
        tag_has_root = _T005_ROOT_ATTR_RE.search(tag) is not None
        if tag_has_view and tag_has_root:
            has_combined_tag = True
            break
        if tag_has_view and not tag_has_root:
            has_view_only = True
            if view_only_lineno is None:
                view_only_lineno = _line_counter.line_at(match.start())
        if tag_has_root and not tag_has_view:
            has_root_only = True

    if has_view_only and has_root_only and not has_combined_tag:
        errors.append(
            DjustWarning(
                "%s -- dj-view and dj-root are on different elements." % relpath,
                hint=(
                    "dj-view and dj-root must be on the same root element. "
                    'Example: <div dj-root dj-view="myapp.views.MyView">'
                ),
                id="djust.T005",
                fix_hint=("Move dj-view and dj-root onto the same element in `%s`." % relpath),
                file_path=filepath,
                line_number=view_only_lineno,
            )
        )


# Django built-in tags the Rust renderer does not implement. Empty since
# `{% ifchanged %}` landed (#2650): every tag Django registers is either a
# native parser arm or a Python handler in djust.template_tags. This set is
# pinned equal to the generated unsupported-tag set the #2533 generator
# derives from the engine (tests/test_generate_template_backend_lists.py,
# ``TestHandWrittenCopiesAgreeWithTheEngine``), so it cannot drift from the
# parser the way the old hand-written regex did (#2540). Only opening tags
# are matched — end tags always accompany their openers.
_UNSUPPORTED_TAGS: frozenset[str] = frozenset()


def _unsupported_tags_re(tags: "frozenset[str] | set[str]") -> "re.Pattern[str]":
    """Build the T011 opening-tag regex for ``tags``; never matches when empty."""
    if not tags:
        return re.compile(r"(?!x)x")
    return re.compile(r"\{%\s*(" + "|".join(sorted(re.escape(t) for t in tags)) + r")\b")


_UNSUPPORTED_TAGS_RE = _unsupported_tags_re(_UNSUPPORTED_TAGS)


def _check_unsupported_tags(
    content: str,
    relpath: str,
    filepath: str,
    errors: list[CheckMessage],
    raw_content: Optional[str] = None,
) -> None:
    """T011: Detect unsupported Django template tags in LiveView templates.

    The Rust renderer silently ignores these tags, rendering an HTML comment
    instead. This check warns developers at startup so they can use workarounds.
    """
    pragmas = content if raw_content is None else raw_content
    has_noqa = "{# noqa: T011 #}" in pragmas or "{# noqa #}" in pragmas
    if has_noqa:
        return

    _line_counter = LineCounter(content)
    for match in _UNSUPPORTED_TAGS_RE.finditer(content):
        tag_name = match.group(1)
        lineno = _line_counter.line_at(match.start())
        errors.append(
            DjustWarning(
                "%s:%d -- unsupported template tag '{%% %s %%}' will be silently "
                "ignored by Rust renderer." % (relpath, lineno, tag_name),
                hint=(
                    "Pre-compute the value in your view and pass it as a context "
                    "variable, or use a supported alternative."
                ),
                id="djust.T011",
                file_path=filepath,
                line_number=lineno,
            )
        )


def _check_click_for_navigation(
    content: str, relpath: str, filepath: str, errors: list[CheckMessage]
) -> None:
    """T010: Detect dj-click with navigation-style data attributes.

    Elements with both dj-click and navigation-style attributes (``data-view``,
    ``data-tab``, ``data-page``, ``data-section``, or the ``dj-value-*`` form of
    each, with an optional ``:type`` suffix) should use dj-patch instead for
    proper URL updates and back-button support.
    """
    tag_re = re.compile(r"<[a-zA-Z][^>]*>", re.DOTALL)
    _line_counter = LineCounter(content)
    for match in tag_re.finditer(content):
        tag = match.group(0)
        has_dj_click = "dj-click" in tag
        has_nav_data = _NAV_DATA_ATTRS.search(tag)

        if has_dj_click and has_nav_data:
            lineno = _line_counter.line_at(match.start())
            # Extract which data attribute was found for better messaging
            nav_match = _NAV_DATA_ATTRS.search(tag)
            nav_attr = nav_match.group(0) if nav_match else "data-*"

            errors.append(
                DjustWarning(
                    "%s:%d -- Element uses dj-click for navigation (%s) — use dj-patch for URL updates and history support."
                    % (relpath, lineno, nav_attr),
                    hint=(
                        "Navigation actions should use dj-patch instead of dj-click. "
                        "dj-patch updates the URL and enables back-button support. "
                        'Example: <button dj-patch="/view?tab=settings">Settings</button>\n'
                        "See: https://docs.djust.dev/guides/navigation"
                    ),
                    id="djust.T010",
                    fix_hint=(
                        "Replace dj-click with dj-patch at line %d in `%s` and handle "
                        "navigation parameters in handle_params() method." % (lineno, relpath)
                    ),
                    file_path=filepath,
                    line_number=lineno,
                )
            )


def _check_deprecated_data_dj_id(
    content: str, relpath: str, filepath: str, errors: list[CheckMessage]
) -> None:
    """T014: Detect deprecated data-dj-id attribute (renamed to dj-id in v1.0).

    data-dj-id was the internal VDOM tracking attribute in pre-1.0 versions.
    It has been renamed to dj-id to be consistent with all other dj- prefixed
    attributes (dj-view, dj-click, dj-model, etc.).
    """
    _line_counter = LineCounter(content)
    for match in _DEPRECATED_DATA_DJ_ID_RE.finditer(content):
        lineno = _line_counter.line_at(match.start())
        errors.append(
            DjustWarning(
                "%s:%d -- deprecated 'data-dj-id' attribute (renamed to 'dj-id' in v1.0)."
                % (relpath, lineno),
                hint=(
                    "data-dj-id has been renamed to dj-id for consistency with other dj- attributes. "
                    "If this is hand-authored HTML, replace data-dj-id with dj-id. "
                    "If it is generated by djust, upgrade to v1.0."
                ),
                id="djust.T014",
                fix_hint=(
                    "Replace 'data-dj-id=' with 'dj-id=' at line %d in `%s`." % (lineno, relpath)
                ),
                file_path=filepath,
                line_number=lineno,
            )
        )


#: A ``{% tag ... %}``: the arguments may hold quoted strings with ``%`` (``title="50% off"``).
_T030_TAG_RE = re.compile(r"""\{%-?\s*(\w+)(?:"[^"\n]*"|'[^'\n]*'|[^"'%]|%(?!\}))*?-?%\}""")
_T030_INCLUDE_RE = re.compile(r"""\{%-?\s*include\s+(["'])([^"'\n]+)\1""")
#: How deep T030 follows literal ``{% include %}`` names (the static walker's ``MAX_INCLUDE_DEPTH``).
_T030_MAX_INCLUDE_DEPTH = 10
_T030_DJ_MODEL_RE = re.compile(r"""(?:^|(?<=[\s]))dj-model=(["'])([^"']+)\1""")
#: Block tags whose body renders into the page exactly when it is emitted, so
#: a dj-model binding in it counts toward the view's write allowlist.
_T030_TRANSPARENT_BLOCK_TAGS = frozenset(
    {
        "if",
        "for",
        "with",
        "block",
        "autoescape",
        "spaceless",
        "localize",
        "localtime",
        "timezone",
        "language",
        "partialdef",
    }
)


def _t030_block_tag_emits_body(name: str) -> bool:
    try:
        from djust._rust import block_tag_handler_emits_body
    except ImportError:
        return False
    return bool(block_tag_handler_emits_body(name))


def _t030_included_bindings(
    name: str, template_dirs: Sequence[str], seen: set[str], depth: int = 0
) -> list[str]:
    """The ``dj-model`` fields of the template a literal ``{% include %}`` names, and of the
    templates it includes the same way (each once, ``_T030_MAX_INCLUDE_DEPTH`` deep)."""
    if depth >= _T030_MAX_INCLUDE_DEPTH:
        return []
    for directory in template_dirs:
        base = os.path.realpath(directory)
        path = os.path.realpath(os.path.join(base, name))
        if path.startswith(base + os.sep) and os.path.isfile(path):
            break
    else:
        return []
    if path in seen:
        return []
    seen.add(path)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            source = fh.read()
    except OSError:
        return []
    fields = [m.group(2) for m in _T030_DJ_MODEL_RE.finditer(source)]
    for include in _T030_INCLUDE_RE.finditer(source):
        fields.extend(_t030_included_bindings(include.group(2), template_dirs, seen, depth + 1))
    return fields


def _check_dj_model_in_custom_block_tag(
    content: str,
    relpath: str,
    filepath: str,
    errors: list[CheckMessage],
    template_dirs: Sequence[str] = (),
) -> None:
    """T030: a ``dj-model`` binding inside the body of a custom block tag.

    The tag's handler decides what of its body reaches the page (a
    permission-gate tag may drop it), so a binding there is never added to the
    view's dj-model write allowlist from the render, unless the handler
    declares ``EMITS_BODY = True``. The field must be listed in
    ``allowed_model_fields`` to be writable. A literal ``{% include %}`` in such a
    body is followed through ``template_dirs``: the included bindings are flagged
    at the include.
    """
    if "dj-model" not in content and "include" not in content:
        return
    tags = list(_T030_TAG_RE.finditer(content))
    names = [m.group(1) for m in tags]
    closers = set(name for name in names if name.startswith("end"))
    stack: list[tuple[str, bool]] = []  # (tag, its body counts)
    cursor = 0
    skip_until: Optional[str] = None
    line_counter = LineCounter(content)

    def warn(position: int, field: str, tag: str, included: Optional[str] = None) -> None:
        if "{{" in field or "{%" in field:
            return
        lineno = line_counter.line_at(position)
        where = ' (in included "%s")' % included if included else ""
        errors.append(
            DjustWarning(
                '%s:%d -- dj-model="%s"%s is inside the body of {%% %s %%}; it is '
                "not writable unless listed in allowed_model_fields."
                % (relpath, lineno, field, where, tag),
                hint=(
                    "A custom block tag decides what of its body reaches the page, "
                    "so its dj-model bindings are not added to the view's write "
                    "allowlist. Add '%s' to the view's allowed_model_fields, move the "
                    "input out of the tag, or declare EMITS_BODY = True on a Rust "
                    "block-tag handler that always emits its body." % field
                ),
                id="djust.T030",
                file_path=filepath,
                line_number=lineno,
            )
        )

    def scan_text(start: int, end: int) -> None:
        opaque = [tag for tag, counts in stack if not counts]
        if not opaque:
            return
        for match in _T030_DJ_MODEL_RE.finditer(content, start, end):
            warn(match.start(), match.group(2), opaque[-1])

    for match in tags:
        name = match.group(1)
        if skip_until is not None:
            if name == skip_until:
                skip_until = None
                cursor = match.end()
            continue
        scan_text(cursor, match.start())
        cursor = match.end()
        if name == "include" and template_dirs:
            opaque = [tag for tag, counts in stack if not counts]
            include = _T030_INCLUDE_RE.match(match.group(0))
            if opaque and include:
                for field in _t030_included_bindings(include.group(2), template_dirs, set()):
                    warn(match.start(), field, opaque[-1], include.group(2))
        if name in ("verbatim", "comment"):
            skip_until = "end" + name
        elif name.startswith("end"):
            opener = name[3:]
            if any(tag == opener for tag, _ in stack):
                while stack and stack.pop()[0] != opener:
                    pass
        elif "end" + name in closers:
            counts = name in _T030_TRANSPARENT_BLOCK_TAGS or _t030_block_tag_emits_body(name)
            stack.append((name, counts))
    if skip_until is None:
        scan_text(cursor, len(content))


def _check_table_section_root(
    content: str, relpath: str, filepath: str, errors: list[CheckMessage]
) -> None:
    """T017 (#1837): Detect dj-view / dj-root on an HTML table-section element.

    A LiveView whose root element is a table-section element (``<tbody>``,
    ``<thead>``, ``<tfoot>``, ``<tr>``, ``<td>``, ``<th>``, ``<caption>``,
    ``<col>``, ``<colgroup>``) renders to *silently broken* output:
    html5ever foster-parents the table elements out of the tree at render
    time. Empirically, a ``<tbody dj-view="...">{% for %}<tr>...{% endfor %}
    </tbody>`` template renders as ``<html><head></head><body>text</body>
    </html>`` -- all the ``<tr>`` / ``<td>`` structure is dropped, leaving
    only text, with NO error (#1837).

    The match is scoped to the SAME tag: ``[^>]*?`` stops at the
    table-section tag's own ``>``, so ``<div dj-view><table><tbody>...`` (the
    root attribute on a wrapping element) never false-matches. The
    word-boundary on the tag name rejects ``<tablefoo`` / ``<trx``.

    SCOPE: this is a static system check only. It does not change the
    renderer's foster-parenting behavior (that is html5ever's HTML5-spec
    parsing); it warns the developer at startup so the silent failure is
    caught before a request hits.
    """
    if _is_check_suppressed("djust.T017"):
        return
    _line_counter = LineCounter(content)
    for match in _DJ_TABLE_SECTION_ROOT_RE.finditer(content):
        lineno = _line_counter.line_at(match.start())
        tag_name = match.group(1).lower()
        attr = match.group(2).lower()
        errors.append(
            DjustWarning(
                "%s:%d -- '%s' is on a <%s> table-section element, which is "
                "foster-parented out of the tree at render time (the rendered "
                "output silently drops the table rows, with no error)."
                % (relpath, lineno, attr, tag_name),
                hint=(
                    "A table-section element (<tbody>, <thead>, <tfoot>, <tr>, "
                    "<td>, <th>, <caption>, <col>, <colgroup>) cannot be a "
                    "standalone parse root -- html5ever foster-parents it. Put "
                    "%s on a wrapping element (the <table> or a surrounding "
                    "<div>) instead. Suppress this check with "
                    "DJUST_CONFIG = {'suppress_checks': ['T017']}." % attr
                ),
                id="djust.T017",
                fix_hint=(
                    "Put `dj-view`/`dj-root` on a wrapping element (the "
                    "`<table>` or a surrounding `<div>`); a table-section "
                    "element is foster-parented at render time and cannot be "
                    "a parse root. (line %d in `%s`)" % (lineno, relpath)
                ),
                file_path=filepath,
                line_number=lineno,
            )
        )


def _check_document_element_root(
    content: str, relpath: str, filepath: str, errors: list[CheckMessage]
) -> None:
    """T025 (#3302): Detect dj-view / dj-root on ``<html>`` or ``<head>``.

    The root must be ``<body>`` or an element inside it. An attribute on
    ``<html>`` or ``<head>`` is unsupported and ignored: the server render is
    unchanged, the client mounts no view, and the page stays a plain HTTP page
    (before, it mounted and replaced the page with its first element).
    (``<body>`` itself is a supported root; its children are the page's
    top-level siblings.)

    ``{% verbatim %}`` regions, HTML comments and ``<script>`` bodies are
    skipped, so a documentation page or a script string can show the mistake.
    ``{# noqa: T025 -- <reason> #}`` on the line, or the line above, silences one
    match (the reason is required, as for T024). SCOPE: static check only; the
    mount-time root detection itself is unchanged.
    """
    if _is_check_suppressed("djust.T025"):
        return
    from .bindings import noqa_state

    scan = _document_root_scan_text(content)
    _line_counter = LineCounter(scan)
    for offset, tag_name, attr in _find_document_roots(scan):
        lineno = _line_counter.line_at(offset)
        state = noqa_state(filepath, lineno, "T025")
        if state == "suppressed":
            continue
        hint = (
            "Put %s on <body>, or on one element inside it that wraps the "
            "page content, such as <div dj-root> or <main dj-root>. "
            "Suppress this check with "
            "DJUST_CONFIG = {'suppress_checks': ['T025']}, or one match with "
            "{# noqa: T025 -- <reason> #}." % attr
        )
        if state == "no-reason":
            hint += " (A noqa comment without a reason does not suppress T025.)"
        errors.append(
            DjustWarning(
                "%s:%d -- '%s' is on <%s>, which is not supported and is ignored: "
                "no live view is mounted and the page stays a plain HTTP page. "
                "Put it on <body> or a <div>." % (relpath, lineno, attr, tag_name),
                hint=hint,
                id="djust.T025",
                fix_hint=(
                    "Move `%s` from `<%s>` to `<body>` or a wrapping element inside it "
                    "(line %d in `%s`)." % (attr, tag_name, lineno, relpath)
                ),
                file_path=filepath,
                line_number=lineno,
            )
        )


# T027 — the explicit-exposure twin of T018. T018 counts a public attribute
# (``self.count = 0``, a class value, a property) as template context, which
# is true under the legacy policy only. Under explicit exposure (ADR-038, the
# default since 2.0) the template gets the declared ``state()`` fields (#4050),
# what ``get_context_data()`` returns and what the framework's providers
# supply, so a view written for the attribute walk renders its undeclared
# names empty, silently. This check names them. A declared field counts as
# supplied when ``get_context_data()`` builds on the base context and the
# field is not ``render=False``.
#
# "Holds" comes from the exposure inventory's AST scan (the names the legacy
# policy would have exported); "reads" and "supplies" come from the same
# helpers T018 and ``djust_typecheck`` use. Same limits as T018: a view whose
# ``get_context_data()`` cannot be followed statically and an inline ``template``
# that uses ``{% extends %}`` are skipped rather than guessed at, and counted in
# one ``DjustInfo``. A ``template_name`` view is read as the runtime reads it: its
# ``{% extends %}`` chain resolved and its ``{% include %}`` partials inlined (#4278).
_T027_HELD_KINDS = frozenset({"instance", "state", "class_value", "property"})


def _t027_template_source(src: str, template_name: Optional[str]) -> Optional[str]:
    """The template source a view renders, as T027 reads it (#4278), or None.

    A ``template_name`` view: the ``{% extends %}`` chain resolved, then the static
    ``{% include %}`` partials inlined, which is what ``JITMixin._get_template_content``
    does at runtime (one path, #1646). An inline ``template`` cannot resolve an
    ``{% extends %}`` at runtime either, so one that has it is None; otherwise only its
    includes are inlined. An error resolving the template is None: the view is skipped,
    never guessed at.
    """
    try:
        from djust._rust import resolve_template_inheritance
        from djust.live_view import LiveView
        from djust.utils import get_template_dirs

        dirs = get_template_dirs()
        has_extends = "{% extends" in src or "{%extends" in src
        if template_name:
            resolved = resolve_template_inheritance(template_name, dirs)
            if resolved:
                return cast(str, LiveView._inline_includes(resolved, dirs))
        if has_extends:
            return None
        return cast(str, LiveView._inline_includes(src, dirs))
    except Exception:  # noqa: BLE001 — not resolvable statically: skip, never guess
        return None


@dataclass(frozen=True)
class HeldTemplateReads:
    """What T027 knows about one view's template (#4278, reused by ``--fix`` in #4209)."""

    label: str
    template_name: Optional[str]
    template_path: str
    #: ``(name, line in the view's own template or None)`` in the order the template reads them.
    refs: tuple[tuple[str, Optional[int]], ...]
    held: frozenset[str]
    declared: frozenset[str]
    supplied: frozenset[str]
    silenced: frozenset[str]

    def _silenced(self, name: str) -> bool:
        return "*" in self.silenced or name in self.silenced

    def count_names(self) -> list[tuple[str, str, Optional[int]]]:
        """``(name, stem, line)`` for ``X_count`` reads of a supplied ``X`` (#4054)."""
        found: list[tuple[str, str, Optional[int]]] = []
        seen: set[str] = set()
        for name, line in self.refs:
            if name in self.supplied or name in seen or name in self.held:
                continue
            if self._silenced(name):
                continue
            stem = name[: -len("_count")] if name.endswith("_count") else ""
            if not stem or stem not in self.supplied:
                continue
            seen.add(name)
            found.append((name, stem, line))
        return found

    def unsupplied(self) -> list[tuple[str, Optional[int]]]:
        """Held names the template reads and nothing supplies, in first-read order."""
        found: list[tuple[str, Optional[int]]] = []
        seen: set[str] = set()
        for name, line in self.refs:
            if name not in self.held or name in self.supplied or name in seen:
                continue
            if self._silenced(name):
                continue
            seen.add(name)
            found.append((name, line))
        return found


ProcessorNames = Union[frozenset, Callable[[], frozenset]]


def held_template_reads(cls: type, processor_names: ProcessorNames) -> "HeldTemplateReads | str":
    """The template reads of one view as T027 computes them, whatever its policy (#4209).

    Returns the reason it cannot instead: ``"no-template"`` (no template it can load
    statically), ``"override"`` (a ``get_context_data()`` T027 cannot follow),
    ``"template"`` (an inline template with ``{% extends %}``, or one that fails to
    resolve) or ``"unreadable"``. ``processor_names`` may be a callable, called only
    once a template was found. Never instantiates the view.
    """
    from djust._internal.exposure.core import provider_contracts_for
    from djust._internal.exposure.providers import registered_components
    from djust.management._exposure_inventory import inventory_view
    from djust.management.commands.djust_typecheck import (
        _extract_context_keys_from_ast,
        _extract_referenced_names,
        _extract_template_locals,
        _template_noqa_names,
    )
    from djust.mixins.context import rendered_state_names

    loaded = _static_template_source(cls)
    if loaded is None:
        return "no-template"
    processors = processor_names() if callable(processor_names) else processor_names
    if _t027_get_context_data_is_too_dynamic(cls):
        return "override"
    own_src, template_name, template_path = loaded
    src = _t027_template_source(own_src, template_name)
    if src is None:
        return "template"
    cls_label = "%s.%s" % (cls.__module__, cls.__qualname__)
    try:
        entries = inventory_view(cls)["names"]
        held = {entry["name"] for entry in entries if entry.get("kind") in _T027_HELD_KINDS}
        declared = {entry["name"] for entry in entries if entry.get("kind") == "state"}
        supplied = (
            _extract_context_keys_from_ast(cls, attributes=False)
            | set(registered_components(cls))
            | _extract_template_locals(src)
            | _get_context_data_chain_keys(cls)
            # Names a mixin's provider contract renders (TenantMixin's ``tenant``): its
            # ``get_context_data()`` sets them by a computed key the AST walk cannot read.
            | {name for contract in provider_contracts_for(cls) for name in contract.rendered}
            # Names the configured TEMPLATES context processors add on every render
            # (``user``, ``perms``, ``messages``, a project processor's keys).
            | processors
        )
        if _get_context_data_reaches_base(cls):
            supplied |= set(rendered_state_names(cls))
        silenced = _template_noqa_names(src)
        refs = _extract_referenced_names(src)
        # The line is the view's own file's; a name read only in a base template or an
        # include has no line there.
        own_lines: dict[str, int] = {}
        for ref_name, ref_line in _extract_referenced_names(own_src):
            own_lines.setdefault(ref_name, ref_line)
    except Exception:  # noqa: BLE001 — a view this cannot read is skipped, not guessed at
        logger.debug("T027: could not statically read %s", cls_label)
        return "unreadable"
    if not template_path:
        try:
            template_path = inspect.getfile(cls)
        except (OSError, TypeError):
            template_path = ""
    return HeldTemplateReads(
        label=cls_label,
        template_name=template_name,
        template_path=template_path,
        refs=tuple((name, own_lines.get(name)) for name, _line in refs),
        held=frozenset(held),
        declared=frozenset(declared),
        supplied=frozenset(supplied),
        silenced=frozenset(silenced),
    )


@register("djust")
def check_unsupplied_template_names(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """T027: a view's template reads a name the view holds but does not supply."""
    errors: list[CheckMessage] = []
    if _is_check_suppressed("djust.T027"):
        return errors
    try:
        from djust._internal.exposure.unsupplied import MIGRATION_GUIDE_URL, context_processor_names
        from djust.live_view import LiveView
    except ImportError:
        return errors

    skipped_override = 0
    skipped_labels: list[str] = []
    skipped_unreadable = 0
    cached_processors: list[frozenset] = []

    def processor_names() -> frozenset:
        if not cached_processors:
            cached_processors.append(context_processor_names())
        return cached_processors[0]

    skipped_template = 0
    discovered = set(_routed_liveview_classes()) | set(_walk_subclasses(LiveView))
    for cls in sorted(
        discovered,
        key=lambda c: (getattr(c, "__module__", ""), getattr(c, "__qualname__", "")),
    ):
        if not _is_application_view(cls):
            continue
        reads = held_template_reads(cls, processor_names)
        if reads == "no-template":
            continue
        if reads == "override":
            skipped_override += 1
            skipped_labels.append("%s.%s" % (cls.__module__, cls.__qualname__))
            continue
        if reads == "template":
            skipped_template += 1
            continue
        if isinstance(reads, str):
            skipped_unreadable += 1
            continue
        cls_label = reads.label
        template_name = reads.template_name
        template_path = reads.template_path
        declared = reads.declared
        for name, stem, line in reads.count_names():
            # #4054: the legacy policy generated ``items_count`` from a supplied
            # ``items``; explicit exposure does not, so the name renders empty.
            errors.append(
                DjustWarning(
                    "%s -- the template reads '%s' %s and nothing supplies it: "
                    "djust 1.x generated it from '%s', explicit exposure does not, so it "
                    "renders as empty string, with no error."
                    % (cls_label, name, _t027_where(line, template_name), stem),
                    hint=(
                        "Use {{ %s|length }} in the template, or return '%s' from "
                        "%s.get_context_data(). See %s. If the name is supplied in a way "
                        "this check cannot follow, silence it with a "
                        "`{# djust_typecheck: noqa %s #}` template comment or "
                        "DJUST_CONFIG = {'suppress_checks': ['T027']}."
                        % (stem, name, cls_label, MIGRATION_GUIDE_URL, name)
                    ),
                    id="djust.T027",
                    fix_hint=(
                        "Replace `{{ %s }}` with `{{ %s|length }}` in the template "
                        "(or supply `%s` from `%s.get_context_data()`)."
                        % (name, stem, name, cls_label)
                    ),
                    file_path=template_path,
                    line_number=line if template_name else None,
                )
            )
        for name, line in reads.unsupplied():
            errors.append(
                DjustWarning(
                    "%s -- the template reads '%s' %s and the view holds it "
                    "as an attribute, but nothing supplies it to the template: under "
                    "explicit exposure it renders as empty string, with no error."
                    % (cls_label, name, _t027_where(line, template_name)),
                    hint=(
                        "Explicit exposure is the default since djust 2.0: a template gets "
                        "the view's declared state() fields and what get_context_data() "
                        "returns, not its other attributes. Declare '%s' with state() (it "
                        "then renders; persisting it or sending it to the browser takes "
                        "persist= or client=True), or return it from %s.get_context_data(); "
                        "a get_context_data() that does not build on super() supplies no "
                        "declared field, and state(render=False) keeps one out. "
                        "See %s. If the name is supplied in a way this check cannot follow, "
                        "silence it with a `{# djust_typecheck: noqa %s #}` template comment "
                        "or DJUST_CONFIG = {'suppress_checks': ['T027']}."
                        % (name, cls_label, MIGRATION_GUIDE_URL, name)
                    ),
                    id="djust.T027",
                    fix_hint=(
                        (
                            "`%s` is declared but not supplied: build `%s.get_context_data()` "
                            "on `super().get_context_data(**kwargs)` (or drop render=False), "
                            'or add `"%s": self.%s` to the dict it returns.'
                            % (name, cls_label, name, name)
                        )
                        if name in declared
                        else (
                            'Declare `%s = state(...)` on `%s`, or add `"%s": self.%s` to '
                            "the dict `%s.get_context_data()` returns."
                            % (name, cls_label, name, name, cls_label)
                        )
                    ),
                    file_path=template_path,
                    line_number=line if template_name else None,
                )
            )
    if skipped_override or skipped_template or skipped_unreadable:
        errors.append(
            DjustInfo(
                "T027: skipped %d view(s) whose get_context_data() cannot be followed "
                "statically%s, %d view(s) whose template could not be resolved (an "
                "inline template with {%% extends %%}, or one that failed to load) and "
                "%d view(s) it could not read -- names those views read are not checked."
                % (
                    skipped_override,
                    (
                        " (%s%s)"
                        % (
                            ", ".join(sorted(skipped_labels)[:5]),
                            ", ..." if len(skipped_labels) > 5 else "",
                        )
                    )
                    if skipped_labels
                    else "",
                    skipped_template,
                    skipped_unreadable,
                ),
                hint=(
                    'Set DJUST_UNSUPPLIED_NAMES = "error" in test settings to fail a render '
                    "that leaves a held name unsupplied, which covers these views at runtime. "
                    "Or suppress this check with DJUST_CONFIG = {'suppress_checks': ['T027']}."
                ),
                id="djust.T027",
            )
        )
    return errors


def _t027_where(line: Optional[int], template_name: Optional[str]) -> str:
    """Where T027 found a read: a line of the view's own template, or a template it pulls in."""
    label = template_name or "<inline>"
    if line is None:
        return "in a template it extends or includes (%s)" % label
    return "at line %d (%s)" % (line, label)


# T026 — a ``{% load %}`` tag's library labels. ``{% load a b %}`` and
# ``{% load x y from lib %}`` (Django's ``from`` form: the last bit).
_LOAD_TAG_RE = re.compile(r"\{%-?\s*load\s+([^%]+?)\s*-?%\}")


def _loaded_library_labels(sources: "list[str]") -> "set[str]":
    labels: "set[str]" = set()
    for source in sources:
        for match in _LOAD_TAG_RE.finditer(_blank_template_comments(source)):
            bits = match.group(1).split()
            if len(bits) >= 3 and bits[-2] == "from":
                labels.add(bits[-1])
            else:
                labels.update(bits)
    return labels


@register("djust")
def check_shared_template_library_names(app_configs: Any, **kwargs: Any) -> list[CheckMessage]:
    """T026: two template libraries the project loads register one tag or filter name.

    Django scopes ``{% load %}`` to the template; djust's Rust engine keeps one
    registry for the process. A name two libraries register moves between
    them on every ``{% load %}`` of either, which drops and re-parses every
    cached template, and a template renders whichever version loaded last
    (Point Guard N-38). Only libraries the project's templates ``{% load %}``
    are compared, so a library only Django's own engine renders (the admin's)
    does not count.
    """
    if _is_check_suppressed("djust.T026"):
        return []
    sources: "list[str]" = []
    for filepath in _iter_template_files(_get_template_dirs()):
        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as fh:
                sources.append(fh.read())
        except OSError:
            continue
    labels = _loaded_library_labels(sources)
    if len(labels) < 2:
        return []
    from djust.template_libraries import shared_library_names

    messages: list[CheckMessage] = []
    for kind, name, libraries in shared_library_names(labels):
        messages.append(
            DjustWarning(
                "Template libraries %s all register the %s '%s'. djust's template "
                "engine has one registry for the process: each {%% load %%} of one "
                "takes the name from the other and every cached template is parsed "
                "again, and a template gets whichever version loaded last."
                % (", ".join("'%s'" % lib for lib in libraries), kind, name),
                hint=(
                    "Register the %s in one library and load that one where it is "
                    "used (rename the other copy). Suppress with "
                    "DJUST_CONFIG = {'suppress_checks': ['T026']}." % kind
                ),
                id="djust.T026",
            )
        )
    return messages
