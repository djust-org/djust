"""
TemplateMixin - Template loading, rendering, and HTML extraction for LiveView.
"""

import asyncio
import functools
import json
import logging
import os
import re
import secrets
import threading
from html import escape as _html_escape
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple, TYPE_CHECKING, cast

from djust._internal.state.held_rows import recorded_render
from djust._internal.render.child_rendering import reconcile_child_render
from ..template_libraries import library_render_scope
from ..utils import get_template_dirs
from .context import _drop_request_scoped_values

if TYPE_CHECKING:  # pragma: no cover — imported only for type hints
    from django.http import HttpRequest

    from ..http_streaming import ChunkEmitter

logger = logging.getLogger(__name__)


def _render_step(method: Callable[..., Any]) -> Callable[..., Any]:
    """Run a render method's body inside ``DJUST_CONFIG["sync_turn_wrapper"]``'s
    ``"render"`` step (#4276): the Rust render walks the sidecar's models (a
    relation the template reads is a query), which ran outside the wrapper.

    Applied UNDER :func:`~djust._internal.state.held_rows.recorded_render`: that decorator must
    stay outermost, or its ``reading(view)`` would make it take its nested branch
    and skip ``render_completed()`` (#4112). The ``_sync_state_to_rust`` and
    ``get_context_data()`` steps inside nest and enter the wrapper no second time.

    A wrapper whose ``__exit__`` suppresses an exception would make the method
    return ``None`` (and ``render_with_diff()``'s caller fail to unpack it, far
    from the cause): a body that did not complete raises ``RuntimeError`` here.
    """

    @functools.wraps(method)
    def stepped(self: Any, *args: Any, **kwargs: Any) -> Any:
        from ..sync_turn import run_sync_step

        completed: list = []

        def body() -> Any:
            result = method(self, *args, **kwargs)
            completed.append(None)
            return result

        result = run_sync_step(self, "render", body)
        if not completed:
            raise RuntimeError(
                "The sync_turn_wrapper suppressed an exception raised by %s.%s()"
                % (type(self).__name__, method.__name__)
            )
        return result

    return stepped


# ---------------------------------------------------------------------------
# Module-level regexes for streaming render split (hoisted for perf — see
# PR review: avoid re.compile() on every request).
# ---------------------------------------------------------------------------

# Match a real root OPEN tag carrying ``dj-root`` as an ATTRIBUTE NAME, on ANY
# element (#2892 — ``<main>``/``<section>``/``<article>`` are the semantically
# right choice for a page's content region, and the div-only pattern silently
# skipped the initial-GET normalisation for them).
#
# * Group 1 is the element name; ``_find_closing_tag_pos`` balances that name.
# * ``html`` / ``head`` / ``body`` are excluded from THIS pattern. ``html`` and
#   ``head`` are never roots: the Rust VDOM's ``find_root``
#   (``crates/djust_vdom/src/parser.rs``) starts at ``<body>``, so a root on
#   them can never agree with the WS frame (the render path warns about such a
#   root, ``_warn_unmatched_root``). ``<body>`` is the root of LAST RESORT
#   (#3302): ``_search_dj_root_open`` tries the ``_BODY_*`` twins below only when
#   nothing inside the page declares a root, so a page that already has one
#   keeps it.
# * QUOTE-AWARE: the tag body is consumed as whole quoted strings or single
#   unquoted characters (``_TAG_BODY_UNIT``), so ``dj-root`` INSIDE an
#   attribute value can never match. A user-supplied
#   ``value="x dj-root onfocus=…"`` is text, not a root — matching it would
#   let the dj-view stamp land inside the value and break out of it (XSS,
#   found in review of #2981).
# * The name must be preceded by whitespace and followed by whitespace, ``=``,
#   ``>`` or ``/`` — so ``dj-root-other``, ``dj-rooted``, ``data-dj-root`` etc.
#   do NOT match.
# * Unquoted units exclude ``<``, so a scan that started at a stray ``<`` stops
#   at the next one instead of running to the next ``>`` (linear, not
#   quadratic, on tag soup with no ``>``).
#
# These patterns locate the root in template SOURCE only
# (``_extract_liveview_root_with_wrapper``, ``_extract_liveview_template_content``,
# ``_search_template_root_open``), where ``{% if %}`` branches are balanced
# (``_find_closing_tag_pos``) and Django comments are masked. In RENDERED HTML
# (the WS frame, the initial-GET shell splice, the streaming split, the
# ``dj-view`` stamp) the root is located by Rust alone
# (``djust._rust.root_content_range`` / ``root_element_span`` /
# ``dj_root_stamp_offsets``, ``crates/djust_live/src/lib.rs::find_root_span``),
# which tokenizes as html5ever does and so agrees with the VDOM's
# ``crates/djust_vdom/src/parser.rs::find_liveview_root`` (#1646, #3031).
# ONE rule picks it, here and there: an embedded ``{% live_render %}`` child's
# wrapper and everything inside it belong to the child (``_embedded_child_spans``)
# and are never the root; of the rest, the first ``dj-root`` in document order
# wins, else the first ``dj-view`` (``_search_dj_root_open`` tries its patterns
# in that order), and only then ``<body>`` itself when it carries the attribute;
# ``<html>`` and ``<head>`` never are.
# ``python/tests/fixtures/root_selection_3031.json`` is the shared corpus all
# three are tested against.
_QUOTED = r""""[^"]*"|'[^']*'"""
_TAG_BODY_UNIT = r"""(?:%s|[^'"<>])""" % _QUOTED
_ROOT_TAG_NAME = r"<(?!(?:html|head|body)(?=[ \t\n\r\f/>]))([A-Za-z][A-Za-z0-9-]*)(?=[ \t\n\r\f/>])"


_ROOT_POLL_ATTRS = ("dj-poll", "dj-poll-interval")


def _root_poll_attrs(html: str) -> Dict[str, str]:
    """The ``dj-poll`` / ``dj-poll-interval`` of the rendered page root's open tag.

    A mount sends the root's content only, so the browser's root element
    keeps its attributes across a live_redirect; the mount frame carries these
    two so the client can give the root the destination view's poll (``{}``:
    the root has none). Attributes are parsed as the browser does (entities
    decoded); the root is found by the same Rust locator as the content.
    """
    from html.parser import HTMLParser

    from .._rust import root_element_span

    span = root_element_span(html) if html else None
    if span is None:
        return {}
    found: Dict[str, str] = {}

    class _OpenTag(HTMLParser):
        def handle_starttag(self, tag: str, attrs: "list[tuple[str, Optional[str]]]") -> None:
            for name, value in attrs:
                if name in _ROOT_POLL_ATTRS and name not in found:
                    found[name] = value or ""

    parser = _OpenTag(convert_charrefs=True)
    parser.feed(html[span[0] : span[1]])
    parser.close()
    return found


def _root_open_re(tag_name: str, attr: str) -> "re.Pattern[str]":
    # The leading lookahead asserts the tag CLOSES before any attribute is
    # tried. Without it, an unclosed tag carrying many ``dj-root`` names
    # (``<a dj-root dj-root …`` with no ``>``) retried the tail scan once per
    # name — quadratic (17 s at 80 KB in review of #3023). With it, an unclosed
    # tag fails in one linear pass, and in a closed tag the first matching
    # name always succeeds.
    closes = r"(?=" + _TAG_BODY_UNIT + r"*>)"
    body = (
        _TAG_BODY_UNIT
        + r"*?(?<=[ \t\n\r\f])"
        + attr
        + r"(?=[ \t\n\r\f=>/])"
        + _TAG_BODY_UNIT
        + r"*>"
    )
    return re.compile(tag_name + closes + body, re.IGNORECASE | re.ASCII)


_DJ_ROOT_RE = _root_open_re(_ROOT_TAG_NAME, "dj-root")

# Same as ``_DJ_ROOT_RE`` for ``dj-view``. Used as a FALLBACK to
# ``_DJ_ROOT_RE``: when a template declares only ``dj-view`` (the
# auto-inferred-dj-root case, see PR #297) and no literal ``dj-root``
# attribute, the dj-root replacement step must still find the root element in
# the page shell — otherwise it falls through to returning the un-normalized
# ``_full_template`` render, leaving HTML comments and as-authored whitespace
# in the initial-GET dj-root that the WS (``render_with_diff``) frame has
# already stripped. That structural mismatch is what triggers the
# first-hydration ``morphChildren`` re-render / flash (#1737), and — when the
# VDOM itself was built from the wrong subtree — the per-event patch failures
# of #2892. The attribute-name boundary also keeps ``<body
# dj-view-transitions>`` and ``dj-viewport-*`` from matching.
_DJ_VIEW_RE = _root_open_re(_ROOT_TAG_NAME, "dj-view")

# ``<body>`` carrying dj-root / dj-view (#3302): the twins of the two patterns
# above that match only the body tag. Group 1 is the element name, as above.
_BODY_TAG_NAME = r"<(body)(?=[ \t\n\r\f/>])"
_BODY_ROOT_RE = _root_open_re(_BODY_TAG_NAME, "dj-root")
_BODY_VIEW_RE = _root_open_re(_BODY_TAG_NAME, "dj-view")
_BODY_TWINS = {_DJ_ROOT_RE: _BODY_ROOT_RE, _DJ_VIEW_RE: _BODY_VIEW_RE}

# Any tag carrying a dj-root / dj-view attribute, INCLUDING the elements the
# two patterns above exclude. Only used to decide whether a page that yielded
# no usable root was trying to declare one (``_warn_unmatched_root``).
_ANY_ROOT_ATTR_RE = _root_open_re(r"<[A-Za-z][A-Za-z0-9-]*(?=[ \t\n\r\f/>])", "dj-(?:root|view)")

# The same on `<html>` / `<head>` only: unsupported and ignored (#3302).
_DOCUMENT_ROOT_ATTR_RE = _root_open_re(r"<(?:html|head)(?=[ \t\n\r\f/>])", "dj-(?:root|view)")

# View classes already warned about an unusable root (one warning per class
# per process — the render path runs on every GET).
_UNMATCHED_ROOT_WARNED: "set[str]" = set()

# Match ``</body>`` tolerating trailing whitespace inside the tag (``</body >``).
_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.IGNORECASE)

# #2663: regions the HTML tokenizer treats as RAW TEXT — ``<script>`` and
# ``<style>`` bodies and HTML comments. Anything tag-shaped inside them is
# text, not markup: a JavaScript comment reading ``<div dj-root>`` must not
# be found as the root element, nor move the div depth counter. Every
# dj-root locating sink in this module searches a MASKED copy (see
# ``_mask_raw_text``) so a phantom tag in a script can never select the
# wrong element and turn the whole document into the liveview template.
#
# #3019: the open and close tags use ``[^<>]*`` (not ``[^>]*``), so a tag
# cannot span into the next one. With ``[^>]*`` every bare ``<script`` (or
# ``</script``) with no ``>`` after it scanned to the end of the document,
# which made the mask quadratic on such input (3 s at 32 000 of them) — the
# same shape #3017 fixed for its ``</head>`` / ``</body>`` / RCDATA patterns.
_RAW_TEXT_RE = re.compile(
    r"<!--.*?(?:-->|\Z)"
    r"|<script\b[^<>]*>.*?(?:</script[^<>]*>|\Z)"
    r"|<style\b[^<>]*>.*?(?:</style[^<>]*>|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def _mask_raw_text(html: str) -> str:
    """Return ``html`` with every raw-text region (script/style body, HTML
    comment) replaced by NULs of the SAME length, so any match position found
    in the masked string indexes the original string unchanged (#2663).

    The match is by tag name, so a ``<style>`` / ``<script>`` inside ``<svg>``
    or ``<math>`` (a foreign element, whose body the HTML parser reads as
    markup) is masked too. Left as is: the root search
    (``_mask_for_root_search``) and its Rust twin (``skip_raw_text_region``)
    apply the same rule and must agree (#1646); making them namespace-aware
    means changing them together."""
    return _RAW_TEXT_RE.sub(lambda m: "\x00" * len(m.group(0)), html)


_COMMENT_CLOSE_RE = re.compile(r"--!?>")
_RAW_CLOSE_RES = {
    name: re.compile(r"</" + name + r"(?=[ \t\n\r\f/>])", re.IGNORECASE)
    # Textarea is RCDATA: entities decode, but tag-shaped contents are text.
    # For root selection/balancing it has the same closing-tag boundary.
    for name in ("script", "style", "textarea")
}


# Character runs ``_scan_html_tag`` skips. Matching them with a compiled
# pattern instead of a per-character Python loop keeps the mask linear in C:
# it runs over the whole page on every mount and full render.
_TAG_NAME_TAIL_RE = re.compile(r"[^ \t\n\r\f/>]*")
_SPACE_OR_SLASH_RUN_RE = re.compile(r"[ \t\n\r\f/]*")
_ATTR_NAME_TAIL_RE = re.compile(r"[^ \t\n\r\f/>=]*")
_SPACE_RUN_RE = re.compile(r"[ \t\n\r\f]*")
_UNQUOTED_VALUE_RE = re.compile(r"[^ \t\n\r\f>]*")
# Inside a tag, '<' and stray quotes are literal parse errors and are masked.
_IN_TAG_MASKED_CHAR_RE = re.compile(r"[<\"']")
_TAG_NAME_RE = re.compile(r"</?([^ \t\n\r\f/>]+)")


def _run_end(pattern: "re.Pattern[str]", text: str, pos: int) -> int:
    """End of the character run ``pattern`` matches at ``pos`` (the run
    patterns above match the empty string, so there is always a match)."""
    match = pattern.match(text, pos)
    return pos if match is None else match.end()


def _scan_html_tag(html: str, start: int) -> "tuple[int, list[tuple[int, int, int, int]]]":
    """End offset and attribute name/value spans for one tag (#3054).

    Quotes only open values immediately after '=' and optional whitespace.
    In an unquoted value or attribute name they are literal parse errors.
    '<' is likewise literal inside a tag; EOF discards an unfinished token.
    Spans are (name start, name end, value start, attribute end).
    An end offset of -1 means EOF discarded the unfinished tag.
    """
    # Inspection owns no emission ranges. Scan plain bytes/characters rather
    # than allocating provenance-bearing slices for every ordinary attribute.
    html = str(html)
    n = len(html)
    i = start + 1
    if i < n and html[i] == "/":
        i += 1
    i = _run_end(_TAG_NAME_TAIL_RE, html, i)
    attrs: list[tuple[int, int, int, int]] = []
    while i < n:
        i = _run_end(_SPACE_OR_SLASH_RUN_RE, html, i)
        if i >= n:
            break
        if html[i] == ">":
            return i + 1, attrs
        begin = i
        # '=' at the start of a name is an unexpected-equals parse error,
        # but belongs to that name rather than starting an empty value.
        name_end = _run_end(_ATTR_NAME_TAIL_RE, html, i + 1)
        i = _run_end(_SPACE_RUN_RE, html, name_end)
        value_start = i
        end = name_end
        if i < n and html[i] == "=":
            i = _run_end(_SPACE_RUN_RE, html, i + 1)
            value_start = i
            if i < n and html[i] in "\"'":
                quote = html[i]
                close = html.find(quote, i + 1)
                if close < 0:
                    return -1, []
                i = close + 1
            else:
                i = _run_end(_UNQUOTED_VALUE_RE, html, i)
            end = i
        attrs.append((begin, name_end, value_start, end))
    return -1, []


# One-entry memo per thread for ``_mask_for_root_search``. Finding a
# root and balancing its close tag both mask the SAME string (the search, then
# ``_find_closing_tag_pos``), so every template-source extract masked it
# twice. The entry holds a reference to its input, so an ``is`` hit can never
# be a different string at a reused address; str is immutable, so the
# mask of the same object cannot change.
_mask_memo = threading.local()


def _mask_for_root_search(html: str) -> str:
    """Length-preserving HTML token walk for root selection and balancing.

    Attribute values, bogus comments and unfinished tags cannot expose tag
    candidates. The original offsets remain suitable for template splicing.
    Root precedence and embedded ownership are decided by the caller.
    """
    if getattr(_mask_memo, "source", None) is html:
        cached: str = _mask_memo.masked
        return cached
    source = html
    masked = _mask_for_root_search_uncached(html)
    _mask_memo.source = source
    _mask_memo.masked = masked
    return masked


def _mask_for_root_search_uncached(html: str) -> str:
    html = str(html)  # Read-only scanner; returned coordinates address the original result.
    out = list(html)
    n = len(html)
    i = html.find("<")
    while 0 <= i < n - 1:
        nxt = html[i + 1]
        if html.startswith("<!--", i):
            if html.startswith(">", i + 4):
                end = i + 5
            elif html.startswith("->", i + 4):
                end = i + 6
            else:
                comment_close = _COMMENT_CLOSE_RE.search(html, i + 4)
                end = n if comment_close is None else comment_close.end()
            out[i:end] = "\x00" * (end - i)
        elif nxt in "!?" or (
            nxt == "/"
            and i + 2 < n
            and (not (html[i + 2].isascii() and html[i + 2].isalpha()) and html[i + 2] != ">")
        ):
            close = html.find(">", i + 2)
            end = n if close < 0 else close + 1
            out[i:end] = "\x00" * (end - i)
        elif nxt.isascii() and (nxt.isalpha() or nxt == "/"):
            end, attrs = _scan_html_tag(html, i)
            if end < 0:
                out[i:] = "\x00" * (n - i)
                break
            # Mask nested '<' and literal quote parse errors throughout tags.
            for m in _IN_TAG_MASKED_CHAR_RE.finditer(html, i + 1, end):
                out[m.start()] = "\x00"
            for begin, _name_end, value_start, attr_end in attrs:
                # A stray '/' before an attribute is a tokenizer parse
                # error, but still separates it from the preceding name.
                if html[begin - 1] == "/":
                    out[begin - 1] = " "
                if attr_end > value_start:
                    out[value_start:attr_end] = "\x00" * (attr_end - value_start)
                    if html[value_start] in "\"'":
                        out[attr_end - 1] = " "
            name = _TAG_NAME_RE.match(html, i, end)
            if name and name.group(1).lower() in _RAW_CLOSE_RES and nxt != "/":
                content_start = end
                raw_close = _RAW_CLOSE_RES[name.group(1).lower()].search(html, end)
                if raw_close:
                    end, _ = _scan_html_tag(html, raw_close.start())
                    if end < 0:
                        end = n
                else:
                    end = n
                if name.group(1).lower() == "textarea":
                    # The element itself may be a root; only its RCDATA is text.
                    content_end = raw_close.start() if raw_close else n
                    out[content_start:content_end] = "\x00" * (content_end - content_start)
                    # Process the real end tag normally too, so quoted values
                    # on a parse-error end tag cannot expose phantom roots.
                    end = content_end
                else:
                    out[i:end] = "\x00" * (end - i)
        else:
            i = html.find("<", i + 1)
            continue
        i = html.find("<", end)
    return "".join(out)


def _search_dj_root_open(html: str, *patterns: "re.Pattern[str]") -> "Optional[re.Match[str]]":
    """Find the FIRST real dj-root/dj-view opening tag in ``html``.

    Tries ``patterns`` in order against a masked copy (see
    :func:`_mask_for_root_search`), so a tag-like string inside
    ``<script>``/``<style>``/``<textarea>``/``<!-- -->`` or a quoted attribute value
    is never selected. When none matches, ``<body>`` itself is the root if it
    carries the attribute (#3302). The returned match's ``start()``/``end()`` index the
    ORIGINAL string (the mask is length-preserving); do not read ``group()``
    from it.
    """
    masked = _mask_for_root_search(html)
    embedded = _embedded_child_spans(html, masked)
    for pattern in patterns:
        if not embedded:
            m = pattern.search(masked)
            if m:
                return m
            continue
        pos = 0
        while True:
            m = pattern.search(masked, pos)
            if m is None:
                break
            span_end = _span_containing(embedded, m.start())
            if span_end is None:
                return m
            pos = span_end
    # #3302: nothing inside the page declares a root, so `<body>` is the root
    # when it carries the attribute.
    for pattern in patterns:
        twin = _BODY_TWINS.get(pattern)
        m = twin.search(masked) if twin is not None else None
        if m:
            return m
    return None


# #3155: an embedded ``{% live_render %}`` child's wrapper
# (``<div dj-view data-djust-embedded="…">``, sticky or not) carries
# ``dj-view``, and the child's own template may carry ``dj-root``. Neither is
# the PAGE's root: on a page with no ``dj-root`` of its own, taking the child's
# wrapper spliced the whole page into the child's slot (two documents, the
# generic form of #3142).
_EMBEDDED_ATTR_TOKEN_RE = re.compile(
    _QUOTED + r"""|(?<=[ \t\n\r\f])(data-djust-embedded|dj-lazy)(?=[ \t\n\r\f=>/])""",
    re.IGNORECASE,
)


# A lazy view's container (``dj-view dj-lazy``) is another view's, like an embedded
# child's wrapper (#3302).
_EMBEDDED_MARKER_RE = re.compile("data-djust-embedded|dj-lazy", re.IGNORECASE)


def _embedded_child_spans(html: str, masked: str) -> "list[tuple[int, int]]":
    """``(start, end)`` of every embedded-child wrapper element in ``html``,
    outermost only, in document order. A wrapper whose close tag is missing
    runs to the end of the document (refuse to guess inside it)."""
    # Attribute names are case-insensitive, as in the Rust twins (#3031).
    if _EMBEDDED_MARKER_RE.search(masked) is None:
        return []
    # ``masked`` is the caller's ``_mask_for_root_search`` copy, so this walk
    # sees exactly the tags the root search does (#2663).
    spans: "list[tuple[int, int]]" = []
    covered = 0
    for m in _DJ_VIEW_RE.finditer(masked):
        if m.start() < covered:
            continue  # inside an embedded child already recorded
        tag = masked[m.start() : m.end()]
        if not any(tok.group(1) for tok in _EMBEDDED_ATTR_TOKEN_RE.finditer(tag)):
            continue
        close_end = _close_in_masked(masked, m.end(), _root_tag_name(html, m))
        covered = len(html) if close_end is None else close_end
        spans.append((m.start(), covered))
    return spans


def _close_in_masked(masked: str, pos: int, tag: str) -> "Optional[int]":
    """End of the close tag balancing the ``tag`` element opened just before
    ``pos``, walked over an ALREADY-masked copy (review of #3163).

    ``_find_closing_tag_pos`` masks its whole input on every call, so using it
    once per embedded wrapper re-masked the document N times. Rendered HTML
    carries no ``{% if %}`` branches, so the plain depth walk suffices here.
    """
    open_re, close_re = _open_close_res(tag)
    depth = 1
    while True:
        close = close_re.search(masked, pos)
        if close is None:
            return None
        opener = open_re.search(masked, pos, close.start())
        if opener is not None:
            depth += 1
            pos = opener.end()
            continue
        depth -= 1
        if depth == 0:
            return close.end()
        pos = close.end()


def _span_containing(spans: "list[tuple[int, int]]", offset: int) -> "Optional[int]":
    """End of the span in ``spans`` containing ``offset``, or ``None``."""
    for start, end in spans:
        if start <= offset < end:
            return end
        if start > offset:
            return None
    return None


@functools.lru_cache(maxsize=64)
def _open_close_res(tag: str) -> "tuple[re.Pattern[str], re.Pattern[str]]":
    """Compiled open/close patterns for ``_find_closing_tag_pos`` (cached:
    the scanner runs on every GET and almost always for the same few tags)."""
    name = re.escape(tag)
    return (
        re.compile(r"<%s(?=[ \t\n\r\f/>{])" % name, re.IGNORECASE),
        # This runs only over token-masked input: quoted '>' and nested
        # '<' are already hidden, and unfinished tags were discarded.
        # HTML ignores attributes and self-closing flags on end tags.
        re.compile(r"</%s(?=[ \t\n\r\f/>])[^>]*>" % name, re.IGNORECASE),
    )


def _root_tag_name(html: str, match: "re.Match[str]") -> str:
    """The element name of a root open tag found by ``_search_dj_root_open``.

    Read from the ORIGINAL string by position (the match ran over a
    length-preserving masked copy, whose group text must not be used)."""
    return str(html)[match.start(1) : match.end(1)].lower()


#: ``{% if %}`` / ``{% elif %}`` / ``{% else %}`` / ``{% endif %}`` (with ``-`` trim marks).
_FLOW_TAG_RE = re.compile(r"\{%-?\s*(if|elif|else|endif)\b.*?-?%\}", re.DOTALL)


def _template_flow_tags(template: str) -> "list[tuple[int, int, str]]":
    """Each branching tag's ``(start, end, kind)`` in ``template``.

    Tags inside ``{% verbatim %}`` (output as literal text) and inside
    ``{% comment %}`` / ``{# #}`` (output nothing) are left out (#4122).
    """
    if "{%" not in template:
        return []
    skipped: "list[tuple[int, int]]" = []
    end_name: Optional[str] = None
    block_start = 0
    for m in _DJANGO_TOKEN_RE.finditer(template):
        token = m.group(0)
        if token.startswith("{#"):
            if end_name is None:
                skipped.append(m.span())
            continue
        if not token.startswith("{%"):
            continue
        content = token[2:-2].strip("- \t\r\n")
        if end_name is not None:
            if content == end_name:
                skipped.append((block_start, m.end()))
                end_name = None
            continue
        name = content.split(None, 1)[0] if content else ""
        if name == "verbatim":
            end_name = "end" + content  # ``{% verbatim x %}`` ends at ``{% endverbatim x %}``
            block_start = m.start()
        elif name == "comment":
            end_name = "endcomment"
            block_start = m.start()
    tags = []
    for m in _FLOW_TAG_RE.finditer(template):
        if not any(a <= m.start() < b for a, b in skipped):
            tags.append((m.start(), m.end(), m.group(1)))
    return tags


def _find_root_close(html: str, match: "re.Match[str]") -> "tuple[int, int] | tuple[None, None]":
    """``(close_start, close_end)`` of the element whose open tag is ``match``."""
    return TemplateMixin._find_closing_tag_pos(html, match.end(), _root_tag_name(html, match))


# #3187: Django template comments in template SOURCE. ``{% comment %}`` blocks
# and ``{# ... #}`` render nothing, so a ``<div dj-root>`` written inside one
# (documentation of the view, say) is not the root. The root search treated it
# as one: the child's VDOM template became the slice from the commented tag to
# the real root's close, and the GET spliced a second full document into the
# base's ``<main>``. ``{# #}`` cannot span lines, as in Django's lexer.
# Django's template lexer token pattern (``django.template.base.tag_re``):
# no DOTALL, so a tag never spans lines, and the leftmost token wins, so
# ``{{ '{#' }}`` is a variable, not the start of a comment.
_DJANGO_TOKEN_RE = re.compile(r"({%.*?%}|{{.*?}}|{#.*?#})")


def _mask_template_comments(template: str) -> str:
    """``template`` with every Django template comment replaced by NULs of the
    same length, so positions found in it index the original (#3187).

    Tokenizes the way Django's ``Lexer`` and the ``comment`` tag do:

    * ``{# ... #}`` on one line is a comment.
    * ``{% comment %}`` (tag name exactly ``comment``, optional note, so
      ``{% comment-box %}`` is not one) runs to the first ``{% endcomment %}``,
      as ``parser.skip_past("endcomment")`` does. An unclosed one is left
      unmasked: Django refuses that template anyway.
    * Inside ``{% verbatim %}`` ... its matching ``{% endverbatim %}`` nothing
      is a tag, so comment syntax there is literal text and stays visible.

    Remaining limits: custom tags that swallow raw content the way ``comment``
    does (a third-party ``{% raw %}``-style block) are not recognized, and a
    ``{% comment %}`` inside such a block would still be masked. Only for
    template SOURCE: rendered HTML carries no template comments, and literal
    ``{# #}`` text on a rendered page (a docs page showing template syntax)
    must stay visible to the root search.
    """
    if "{#" not in template and "comment" not in template:
        return template
    spans: "list[tuple[int, int]]" = []
    verbatim_end: Optional[str] = None
    comment_start: Optional[int] = None
    for m in _DJANGO_TOKEN_RE.finditer(template):
        token = m.group(0)
        is_block = token.startswith("{%")
        content = token[2:-2].strip() if is_block else ""
        if verbatim_end is not None:
            if is_block and content == verbatim_end:
                verbatim_end = None
            continue
        if comment_start is not None:
            if is_block and content == "endcomment":
                spans.append((comment_start, m.end()))
                comment_start = None
            continue
        if token.startswith("{#"):
            spans.append(m.span())
        elif is_block:
            if content[:9] in ("verbatim", "verbatim "):
                verbatim_end = "end" + content
            elif content.split(None, 1)[:1] == ["comment"]:
                comment_start = m.start()
    if not spans:
        return template
    out: "list[str]" = []
    last = 0
    for a, b in spans:
        out.append(template[last:a])
        out.append("\x00" * (b - a))
        last = b
    out.append(template[last:])
    return "".join(out)


def _search_template_root_open(template: str) -> "Optional[re.Match[str]]":
    """:func:`_search_dj_root_open` for template SOURCE, ignoring Django
    template comments (#3187). The match indexes ``template``."""
    return _search_dj_root_open(_mask_template_comments(template), _DJ_ROOT_RE, _DJ_VIEW_RE)


# ---------------------------------------------------------------------------
# #2999: whitespace between inline-level siblings
# ---------------------------------------------------------------------------

_BLOCK_TAG_RE = re.compile(r"<([A-Za-z][^\s/>]*)")

# The egress normalizer hides whitespace-preserving blocks behind
# ``__PRESERVED_BLOCK_<n>__`` placeholders. Page text that already spells the
# placeholder's core (a user-supplied value, a page documenting this very
# function) is escaped to ``PRESERVED_BLOCK_~`` for the duration of the pass, so
# only the normalizer's own placeholders are ever treated as one, and the
# escape is undone at the end. ``djust_core::html_whitespace`` does the same.
_MARKER_CORE = "PRESERVED_BLOCK_"
_MARKER_CORE_ESCAPED = "PRESERVED_BLOCK_~"
_PLACEHOLDER_RE = re.compile(r"__PRESERVED_BLOCK_([0-9]+)__")
_COMMENT_RE = re.compile(r"<!--(?!\s*/?dj-if\b).*?-->", re.DOTALL)


def _escape_joined_markers(html: str, joins: List[int], cat: Callable[[List[str]], str]) -> str:
    """Escape a placeholder core that removing a comment spelled out.

    ``PRESERVED_<!-- x -->BLOCK_0__`` reads ``PRESERVED_BLOCK_0__`` once the
    comment is gone, and was not escaped up front because the input did not
    contain it. An occurrence straddling a join is page text, unless it only
    exists by borrowing an underscore of one of the normalizer's own
    placeholders (whose real text starts with ``<``).
    """
    core = len(_MARKER_CORE)
    straddling: List[int] = []
    for j in joins:
        k = html.find(_MARKER_CORE, max(0, j - core + 1), j + core - 1)
        while k != -1:
            if k < j < k + core and (not straddling or straddling[-1] != k):
                straddling.append(k)
            k = html.find(_MARKER_CORE, k + 1, j + core - 1)
    if not straddling:
        return html
    straddling = sorted(set(straddling))
    forged = set(straddling)
    ours = [
        (m.start(), m.end()) for m in _PLACEHOLDER_RE.finditer(html) if m.start() + 2 not in forged
    ]
    parts: List[str] = []
    cursor = 0
    for k in straddling:
        if any(a < k + core and k < b for a, b in ours):
            continue
        parts.extend((html[cursor : k + core], "~"))
        cursor = k + core
    if not parts:
        return html
    parts.append(html[cursor:])
    return cat(parts)


#: What ``get_template()`` sets on a ``template_name`` view, restored with its
#: kept result (#4299).
_GET_TEMPLATE_ATTRS = (
    "_full_template",
    "_authenticated_partial_root",
    "_authenticated_partial_root_origin",
    "_authenticated_template_source",
    "_named_partial_jit_source",
    "_shell_child_source",
)
#: Methods the ``template_name`` build calls; overriding one opts out of the kept copy.
_GET_TEMPLATE_HELPERS = (
    "_build_template_from_name",
    "_needs_authenticated_partial_root",
    "_extract_liveview_root_with_wrapper",
    "_retain_root_partial_definitions",
    "_normalize_source_for_render",
    "_strip_comments_and_whitespace",
)


PAGE_ROOT_RENDER = "_djust_page_root_render"

#: Stands in for the root in a page shell rendered without it (#4397). Random
#: per process, so no template or value can produce it.
_SHELL_ROOT_MARKER = "<!--djust-root-%s-->" % secrets.token_hex(8)
_SHELL_SOURCES: Dict[str, Optional[str]] = {}
#: ``_child_shell_without_root`` results, kept apart from ``_SHELL_SOURCES`` so
#: one kind of page does not evict the other's entries (#4419).
_CHILD_SHELL_SOURCES: Dict[str, Optional[str]] = {}
_SHELL_SOURCES_MAX = 64
#: A cache miss, told apart from a cached ``None`` in a single lookup.
_MISSING: Any = object()
_INHERITANCE_TAG_RE = re.compile(r"{%-?\s*(?:extends|block|partialdef)\b")


def _shell_without_root(source: str) -> Optional[str]:
    """The page template with its root element replaced by a marker (#4397).

    The page shell is rendered around the root, which the view's own Rust
    renderer has already rendered: evaluating the root's markup a second time
    in the shell only to cut it out cost a whole extra template render. Found
    with the locator ``_extract_liveview_root_with_wrapper`` uses. None (the
    shell renders the whole template, as before) for a template using
    inheritance or partials, where the root cannot be cut out of the source
    without changing block scopes or the template's identity, and for one
    without a balanced root.
    """
    # One lookup, not ``in`` then ``[]``: on the free-threaded build another
    # thread may ``.clear()`` the cache between the two (#4419).
    cached = _SHELL_SOURCES.get(source, _MISSING)
    if cached is not _MISSING:
        return cast(Optional[str], cached)
    shell: Optional[str] = None
    if not _INHERITANCE_TAG_RE.search(source):
        masked = _mask_template_comments(source)
        opening = _search_dj_root_open(masked, _DJ_ROOT_RE, _DJ_VIEW_RE)
        if opening is not None:
            end = _find_root_close(masked, opening)[1]
            if end is not None:
                shell = source[: opening.start()] + _SHELL_ROOT_MARKER + source[end:]
    if len(_SHELL_SOURCES) >= _SHELL_SOURCES_MAX:
        _SHELL_SOURCES.clear()
    _SHELL_SOURCES[source] = shell
    return shell


#: A tag in the root region that changes the source around it once cut out.
_CHILD_ROOT_REGION_TAG_RE = re.compile(
    r"{%-?\s*(?:extends|block|endblock|partialdef|endpartialdef|partial|load)\b"
)
#: A path an ``{% extends %}`` or ``{% include %}`` resolves against its template's own name.
_RELATIVE_TEMPLATE_PATH_RE = re.compile(r"{%-?\s*(?:extends|include)\s+[\"']\.\.?/")
_EXTENDS_STUB_RE = re.compile(r"^\s*\{%\s*extends\s+[^%]*%\}\s*$")


def _child_shell_without_root(child_source: str) -> Optional[str]:
    """The child template of an ``{% extends %}`` page with its root element
    replaced by the shell marker (#4408), or None.

    The page keeps ``{% extends %}``: the parent chain, block scopes and
    ``block.super`` are resolved at render time exactly as for the whole page,
    only the root's markup is not in the child's block any more. Refused (the
    shell renders the whole page, as before) when the root region holds a tag
    that shapes the source around it (a block boundary, ``load``, a partial)
    or when the child names a template relative to its own path, which the
    shell, rendered from a source string, could not resolve the same way. The
    root in a branch not taken or in a loop is caught where the shell is
    rendered: the marker is not there exactly once, and the whole page renders.
    """
    # A single lookup, as in ``_shell_without_root`` (#4419).
    cached = _CHILD_SHELL_SOURCES.get(child_source, _MISSING)
    if cached is not _MISSING:
        return cast(Optional[str], cached)
    shell: Optional[str] = None
    if not _RELATIVE_TEMPLATE_PATH_RE.search(child_source):
        masked = _mask_template_comments(child_source)
        opening = _search_dj_root_open(masked, _DJ_ROOT_RE, _DJ_VIEW_RE)
        if opening is not None:
            end = _find_root_close(masked, opening)[1]
            if end is not None and not _CHILD_ROOT_REGION_TAG_RE.search(
                masked, opening.start(), end
            ):
                shell = child_source[: opening.start()] + _SHELL_ROOT_MARKER + child_source[end:]
    if len(_CHILD_SHELL_SOURCES) >= _SHELL_SOURCES_MAX:
        _CHILD_SHELL_SOURCES.clear()
    _CHILD_SHELL_SOURCES[child_source] = shell
    return shell


def _shell_reads(
    shell_source: str, template_name: Optional[str] = None
) -> Optional[FrozenSet[str]]:
    """The context names the root-less page shell reads, or None for "any" (#4408).

    From the Rust engine's dependency walk, the one the partial renderer trusts
    to skip a node, over every template of the ``{% extends %}`` chain (a
    parent's blocks and ``block.super`` bodies included): an ``{% include %}``,
    a block or assignment tag, or a tag handler that did not declare
    ``READS_ONLY_ARGS`` reads any name, and the shell then gets the whole
    context as before. ``csrf_token`` is added: the engine's
    ``{% csrf_token %}`` reads it without naming it.
    """
    from .. import _rust
    from djust._internal.render.render_caches import render_caches_enabled
    from .jit import _remember_shell_reads, _shell_reads_cache

    extract = getattr(_rust, "extract_context_reads", None)
    if extract is None:
        return None
    template_dirs = get_template_dirs()
    # Kept per shell source, template name and dirs while ``DEBUG`` is off
    # (#4417): every page load parsed the child and walked its chain again.
    # ``clear_template_source_caches`` forgets it with the other template caches.
    key = None
    if render_caches_enabled():
        key = (shell_source, template_name, tuple(template_dirs))
        cached = _shell_reads_cache.get(key, _MISSING)
        if cached is not _MISSING:
            return cast(Optional[FrozenSet[str]], cached)
    try:
        names = extract(shell_source, template_dirs, template_name)
    except Exception as exc:  # noqa: BLE001 - not a reason to fail the page
        from djust._internal.exposure.diagnostics import log_failure_for

        # The shell then gets every name, as before #4408. Not kept: a
        # template fixed on disk is read again on the next page load.
        log_failure_for(logger, (), exc, "page-shell reads could not be listed", level="debug")
        return None
    reads = None if names is None else frozenset(names) | _SHELL_ALWAYS_READS
    if key is not None:
        _remember_shell_reads(key, reads)
    return reads


#: Names the page shell is given even when its source does not name them (#4408).
_SHELL_ALWAYS_READS = frozenset({"csrf_token"})


def _page_root_render(view: Any) -> bool:
    """Whether this root render is a page load's, with its baseline next (#4397).

    Set by the HTTP GET for the one render of its root; taken here, so no other
    render of the view sees it. A view with ``temporary_assigns`` keeps two
    renders: ``render()`` resets those values between the page and the baseline,
    and the sync does not name them as changed.
    """
    return bool(view.__dict__.pop(PAGE_ROOT_RENDER, False)) and not getattr(
        view, "temporary_assigns", None
    )


class TemplateMixin:
    """Template-related methods: get_template, render, render_full_template, render_with_diff,
    and various HTML extraction/stripping helpers."""

    if TYPE_CHECKING:
        # Cooperating attributes/methods supplied by the host class (LiveView)
        # and sibling mixins. Declared type-only so the strict-island mypy run
        # resolves them on this mixin without a runtime change — the real
        # definitions live on LiveView / the other mixins (this mixin is never
        # instantiated standalone). See streaming.py for the same pattern.
        template: Optional[str]
        template_name: Optional[str]
        _full_template: Optional[str]
        _named_partial_jit_source: Optional[str]
        _authenticated_partial_root: bool
        _authenticated_partial_root_origin: Optional[str]
        _authenticated_template_source: Optional[str]
        _rust_view: Any
        _current_html_size: Optional[int]
        _previous_html_size: Optional[int]
        _rust_render_timing: Any
        _sync_done_this_cycle: bool

        def _csrf_token_for_render(self, request: Optional[Any] = None) -> Optional[str]: ...

        def _observe_loop_render_cache(self) -> None: ...

        def get_context_data(self, **kwargs: Any) -> Dict[str, Any]: ...

        def _context_for_render(
            self, preloaded_context: Optional[Dict[str, Any]] = None
        ) -> Dict[str, Any]: ...

        def _apply_context_processors(
            self, context: Dict[str, Any], request: Any
        ) -> Dict[str, Any]: ...

        def _initialize_rust_view(self, request: Any = None) -> None: ...

        def _sync_state_to_rust(
            self, preloaded_context: Optional[Dict[str, Any]] = None
        ) -> bool: ...

        def _record_dj_model_fields_from_rust(self, rust_view: Any) -> None: ...

        def _reset_temporary_assigns(self) -> None: ...

        def _extract_handler_metadata(self) -> Dict[str, Dict[str, Any]]: ...

    def get_template(self) -> str:
        """
        Get the Rust template source for this view.

        Supports template inheritance via {% extends %} and {% block %} tags.
        Templates are resolved using Rust template inheritance for performance.

        For templates with inheritance, extracts only [dj-root] content
        for VDOM tracking to avoid tracking the entire document.
        """
        if self.template:
            source = self.template
            needs_root = self._needs_authenticated_partial_root(source)
            if needs_root:
                self._full_template = source
            elif getattr(self, "_authenticated_partial_root", False):
                self._full_template = None
            self._authenticated_partial_root = needs_root
            self._authenticated_partial_root_origin = None
            self._authenticated_template_source = source if needs_root else None
            return source
        elif self.template_name:
            return self._get_template_from_name()
        else:
            raise ValueError("Either template_name or template must be set")

    def _get_template_from_name(self) -> str:
        """``get_template()`` for a ``template_name`` view, kept per class (#4299).

        Every live mount calls ``get_template()`` (the Rust view's
        initialization, and before #4299 the page-shell reconstruction too),
        and each call loaded the template, resolved its inheritance, searched
        for the root and bridged its tag libraries again. The result and the
        attributes it sets depend on the view class, ``template_name``, the
        template directories and the template's text, so while render caches
        are on (``DEBUG`` off) they are kept per that key: the template is
        still loaded (a dict lookup under Django's cached loader), and a loader
        that serves new text builds again. A Django 6 named partial is not
        kept. A template refresh (hot reload, a change of ``DEBUG``,
        ``TEMPLATES`` or ``INSTALLED_APPS``) clears them with the other render
        caches.
        """
        from djust._internal.render.render_caches import render_caches_enabled
        from .jit import _get_template_cache, _remember_get_template

        # A class that overrides a helper of the build may read instance state
        # in it, so its result is not kept. A hit skips the build's tag-library
        # bridging too; the miss that filled the entry already bridged them
        # into the process-wide registries the later renders use.
        cls = type(self)
        name = cast(str, self.template_name)
        key = None
        if (
            render_caches_enabled()
            and "#" not in name
            and all(
                getattr(cls, helper, None) is getattr(TemplateMixin, helper)
                for helper in _GET_TEMPLATE_HELPERS
            )
        ):
            from djust._internal.render.render_caches import request_template

            template = request_template(getattr(self, "request", None), name)
            source = getattr(getattr(template, "template", None), "source", None)
            if isinstance(source, str):
                key = (cls, name, tuple(get_template_dirs()), source)
        if key is not None:
            hit = _get_template_cache.get(key)
            if hit is not None:
                result, attrs = hit
                for attr, value in attrs:
                    setattr(self, attr, value)
                return result
        result = self._build_template_from_name()
        if key is not None:
            attrs = tuple((attr, getattr(self, attr, None)) for attr in _GET_TEMPLATE_ATTRS)
            _remember_get_template(key, (result, attrs))
        return result

    def _build_template_from_name(self) -> str:
        """The uncached ``template_name`` branch of :meth:`get_template`."""
        template_name = cast(str, self.template_name)
        # Load the raw template source
        from django.template import loader

        template = loader.get_template(template_name)
        # Set on every path, the named-partial early return included, so a
        # value from an earlier build never reaches the page shell (#4418).
        self._named_partial_jit_source = None
        self._shell_child_source = None
        # Django's named-partial source is empty when template debugging is
        # off. Validate the requested partial first, then use the owning
        # backend's base source for extraction and the native include loader
        # to execute only that partial with its defining origin.
        import django

        base_name, separator, partial_name = template_name.partition("#")
        if django.VERSION >= (6, 0) and separator and partial_name:
            from djust._internal.render.named_partials import selected_partial_source

            base = template.backend.get_template(base_name)
            base_source = base.template.source
            extraction_source = selected_partial_source(base_source, base_name, partial_name)
            include = "{% include " + json.dumps(template_name) + " %}"
            self._full_template = include
            self._authenticated_partial_root = True
            self._authenticated_partial_root_origin = base_name
            self._authenticated_template_source = include
            self._named_partial_jit_source = extraction_source
            return extraction_source
        template_source = template.template.source

        # A root reached through a partial needs its caller's actual control
        # flow. Keep inheritance intact and let the Rust renderer select the
        # authenticated root after rendering, rather than slicing its source.
        self._authenticated_partial_root = self._needs_authenticated_partial_root(
            template_source, template_name
        )
        self._authenticated_partial_root_origin = (
            template_name if self._authenticated_partial_root else None
        )
        self._authenticated_template_source = (
            template_source if self._authenticated_partial_root else None
        )

        # Check if template uses {% extends %} - if so, resolve inheritance in Rust
        if "{% extends" in template_source or "{%extends" in template_source:
            # Template directories in the EXACT same order Django searches.
            # Shared with ``render_full_template`` step 2 via the single
            # ``get_template_dirs()`` helper so the two paths can never drift
            # apart on which backends honor APP_DIRS (#1646 parallel-path
            # cure). Re-implementing this inline here ONLY recognized the
            # stock Django backend, so under djust's own backend (the
            # ``djust new`` scaffold) the app-template dirs were dropped and
            # ``resolve_template_inheritance`` raised "Template not found"
            # → swallowed → fragment-only on the initial GET (#1801).
            template_dirs_str = get_template_dirs()

            # Get the actual path Django resolved for verification
            django_resolved_path = (
                template.origin.name if hasattr(template, "origin") and template.origin else None
            )

            # --- Resolve template inheritance in Rust ---
            # A resolution error RAISES (2.0). Before, it logged a warning
            # and served the dj-root fragment WITHOUT the base template's
            # <head> (#1801), which hid a misconfigured template dir behind
            # a page that half-worked.
            from djust._rust import resolve_template_inheritance

            try:
                resolved = resolve_template_inheritance(template_name, template_dirs_str)
            except Exception as e:
                raise RuntimeError(
                    f"djust could not resolve template inheritance for "
                    f"{template_name!r} (searched {len(template_dirs_str)} template "
                    f"dirs: {template_dirs_str}): {e}"
                ) from e

            # Verify Rust found the same template as Django
            if django_resolved_path:
                rust_would_find = None
                for template_dir in template_dirs_str:
                    candidate = os.path.join(template_dir, template_name)
                    if os.path.exists(candidate):
                        rust_would_find = os.path.abspath(candidate)
                        break

                if rust_would_find and os.path.abspath(django_resolved_path) != rust_would_find:
                    logger.warning(
                        "Template resolution mismatch! Django found: %s, "
                        "Rust found: %s, Template dirs order: %s...",
                        django_resolved_path,
                        rust_would_find,
                        template_dirs_str[:3],
                    )

            # Keep inheritance intact for the initial GET: source flattening
            # loses runtime block.super scopes and their parent bodies.
            self._full_template = "{% extends " + json.dumps(template_name) + " %}"

            # For VDOM tracking, prefer the child template source — it contains
            # the dj-root block directly without base template surrounding HTML,
            # making extraction simpler and immune to Issue #365 miscount.
            # Fall back to resolved if dj-root is only in the base template.
            #
            # Use the anchored-attribute regexes (NOT a naive substring): a
            # naive ``"dj-root" in template_source`` matches the token ANYWHERE
            # — including documentation/example code that merely *displays*
            # ``dj-root``/``dj-view`` as text, or another word containing it as
            # a substring (``adj-view``). When the real ``<div dj-root>`` lives
            # in the BASE template and the child only mentions the tokens in
            # text, the substring check wrongly picks the child as the VDOM
            # source → extraction finds no real dj-root → render_full_template
            # nests the whole page (two <!DOCTYPE>/two <footer>). The regexes
            # require a REAL ``<div ... dj-root/dj-view ...>`` tag (#1746).
            vdom_source = (
                template_source if _search_template_root_open(template_source) else resolved
            )
            # The page shell can be rendered around a root in the child (#4408).
            if vdom_source is template_source:
                self._shell_child_source = template_source
            vdom_template = self._extract_liveview_root_with_wrapper(vdom_source)

            # CRITICAL: Strip comments and whitespace from template BEFORE Rust VDOM sees it
            vdom_template = self._normalize_source_for_render(vdom_template)

            logger.debug(
                "[LiveView] Template inheritance resolved (%d chars), "
                "extracted liveview-root for VDOM (%d chars)",
                len(resolved),
                len(vdom_template),
            )
            return vdom_template

        # No template inheritance - store full template and extract liveview-root for VDOM
        self._full_template = template_source
        extracted = self._extract_liveview_root_with_wrapper(template_source)
        extracted = self._normalize_source_for_render(extracted)

        logger.debug(
            "[LiveView] No inheritance - extracted and stripped liveview-root: "
            "%d chars (from %d chars)",
            len(extracted),
            len(template_source),
        )
        return extracted

    @staticmethod
    def _needs_authenticated_partial_root(source: str, template_name: Optional[str] = None) -> bool:
        # Django's built-in partials start in 6.0. Older Django versions retain
        # the existing render and lazy-registration paths unchanged.
        import django

        if django.VERSION < (6, 0):
            return False
        # The planner follows includes and inheritance conservatively, including
        # dynamic references. Only template syntax can lead to a partial root.
        if "{%" not in source or not any(
            tag in source for tag in ("partial", "include", "extends")
        ):
            return False
        from .._rust import template_needs_authenticated_partial_root

        return template_needs_authenticated_partial_root(source, get_template_dirs(), template_name)

    def _normalize_source_for_render(self, source: str) -> str:
        from djust._internal.render.render_provenance import _needs_provenance

        # Grant authority only to original literals. Normalize tracked OUTPUT
        # later, where replacements can invalidate their exact byte intervals.
        if _needs_provenance(source):
            return source
        # One HTTP GET calls ``get_template()`` several times (the GET body,
        # the template-hash slot, the Rust view's initialization), and each
        # call normalized the same source again — ~100 KB three times per
        # page. The result is a pure function of the source and of the
        # normalizer, so it is cached on the class, keyed by both: an edited
        # template (hot reload) is a new key, and so is an overridden or
        # patched normalizer.
        strip = self._strip_comments_and_whitespace
        key = (source, getattr(strip, "__func__", strip))
        cls = type(self)
        cache = cls.__dict__.get("_djust_normalized_sources")
        if cache is None:
            cache = {}
            setattr(cls, "_djust_normalized_sources", cache)
        normalized = cache.get(key)
        if normalized is None:
            normalized = strip(source)
            if len(cache) >= 8:
                cache.clear()
            cache[key] = normalized
        return normalized

    @recorded_render
    @_render_step
    def render(self, request: Optional["HttpRequest"] = None) -> str:
        """
        Render the view to HTML.

        Returns the rendered HTML from the template. For WebSocket updates,
        caller should use _extract_liveview_content() to get innerHTML only.

        After rendering, temporary_assigns and streams are reset to free memory.

        Args:
            request: The request object

        Returns:
            Rendered HTML with embedded handler metadata
        """
        self._initialize_rust_view(request)
        self._sync_state_to_rust()
        # #4151: register self as the view being rendered, as
        # ``render_with_diff`` and ``render_full_template`` do (#1784), so the
        # form tags (``{% live_field view ... %}``) and ``{% live_render %}``
        # resolve ``view`` here too. An explicit view cannot put ``view`` in its
        # context (it is a reserved name), and the Rust engine's JSON context
        # cannot carry the view under either policy.
        from ..templatetags.live_tags import active_parent_view

        with active_parent_view(self), library_render_scope():
            from djust._internal.render.render_provenance import render_html

            page_root = _page_root_render(self)
            html = render_html(self._rust_view, self.get_template(), page_root=page_root)

        # Record the dj-model auto-allowlist (CWE-915 mass-assignment guard):
        # the template's dj-model bindings (template text only) that this
        # view's current state renders; see
        # ModelBindingMixin._record_dj_model_fields_from_rust.
        self._record_dj_model_fields_from_rust(self._rust_view)

        # Inject handler metadata for client-side decorators
        html = self._inject_handler_metadata(html, request=request)

        from djust._internal.state.lazy_containers import register_lazy_containers

        html = register_lazy_containers(self, request, html)
        # Reset temporary assigns and streams to free memory after rendering
        self._reset_temporary_assigns()

        return html

    def _inject_handler_metadata(self, html: str, request: Optional["HttpRequest"] = None) -> str:
        """
        Inject handler metadata script into HTML.

        Adds a <script> tag that sets window.handlerMetadata with
        decorator metadata for all handlers. When ``request.csp_nonce`` is
        set (django-csp with ``CSP_INCLUDE_NONCE_IN``), the emitted script
        carries the nonce so apps can drop ``'unsafe-inline'`` from
        ``CSP_SCRIPT_SRC`` (see #655).
        """
        # Extract metadata
        metadata = self._extract_handler_metadata()

        # Skip injection if no metadata
        if not metadata:
            logger.debug("[LiveView] No handler metadata to inject, skipping script injection")
            return html

        logger.debug("[LiveView] Injecting handler metadata script for %s handlers", len(metadata))

        # CSP nonce support (#655): if a nonce is available on the request,
        # emit a nonce attribute so apps can drop 'unsafe-inline' from their
        # CSP script-src directive. Fall through to no-nonce output when
        # django-csp is not installed or the request doesn't carry one —
        # backward compatible with apps still using 'unsafe-inline'.
        req = request if request is not None else getattr(self, "request", None)
        from ..security.json_script import escape_json_for_script
        from ..utils import get_csp_nonce

        nonce = get_csp_nonce(req)
        nonce_attr = f' nonce="{nonce}"' if nonce else ""

        # Build script tag. ``metadata`` is handler names and decorator settings written by the
        # developer, but ``json.dumps`` leaves ``<``, ``>`` and ``&`` raw, so the JSON is
        # script-escaped here rather than trusted (#3819).
        script = f"""
<script{nonce_attr}>
// Handler metadata for client-side decorators
window.handlerMetadata = window.handlerMetadata || {{}};
Object.assign(window.handlerMetadata, {escape_json_for_script(json.dumps(metadata))});
</script>"""

        # Inject once, before the document's real </body> (else its real
        # </html>, else at the end). #3018: this was
        # ``html.replace("</body>", …)``, which put the script before EVERY
        # ``</body>`` string — including one inside an inline script, a
        # comment or a <textarea>. The lookups run on the length-preserving
        # masked copy #3017 introduced for the CSRF meta and client scripts.
        from .post_processing import _find_body_close, _find_html_close, _mask_document_text

        masked = _mask_document_text(html)
        close = _find_body_close(masked)
        if close < 0:
            close = _find_html_close(masked)
        if close >= 0:
            html = html[:close] + script + "\n" + html[close:]
            logger.debug("[LiveView] Injected metadata script before the closing tag")
        else:
            html = html + script
            logger.debug("[LiveView] Appended metadata script to end of HTML")

        return html

    def _strip_comments_and_whitespace(self, html: str) -> str:
        """
        Strip HTML comments and normalize whitespace to match Rust VDOM parser behavior.

        IMPORTANT: Preserve whitespace inside <pre>, <code>, <textarea>, <script>,
        and <style> tags.

        IMPORTANT (#1927): ``<script>`` and ``<style>`` are whitespace-preserving
        in the Rust VDOM parser (``crates/djust_vdom/src/parser.rs:475`` —
        ``matches!(tag_ref, "pre" | "code" | "textarea" | "script" | "style")``),
        and this normalizer exists explicitly to "match Rust VDOM parser
        behavior" — yet it previously collapsed whitespace ONLY around
        ``<pre>``/``<code>``/``<textarea>``. The ``sub(r"\\s+", " ", html)``
        pass below turned every newline inside an inline ``<script>`` into a
        single space, collapsing the whole body onto ONE line. A ``//`` line
        comment then swallows the rest of the script, so an inline
        ``<script>`` inside the dj-root silently never executed — its
        ``addEventListener`` was never called, with no console error (the live
        symptom #1927/#1848's ``_runInsertedScripts`` fix could not cure
        because the script was already neutered before any morph re-execution).
        This is the #1646 parallel-path-drift twin of the Rust parser's
        preserve set: keep the two in lock-step. Collapsing whitespace inside a
        ``<style>`` block can likewise corrupt CSS, so both are preserved
        verbatim.

        IMPORTANT (#1678): Preserve ``<!--dj-if …-->`` / ``<!--/dj-if-->``
        boundary markers. These are load-bearing VDOM structure — the Rust
        parser counts them as significant children and the client differ
        resolves patch paths against them — NOT cosmetic comments. The Rust
        VDOM parser keeps them, so stripping them here desynced the hydrated
        mount HTML (and SSE / recovery HTML) from the server's ``last_vdom``:
        the client DOM lost every dj-if marker while the server vdom kept
        them, so on a multi-``{% if %}`` container (e.g. a tabbed dashboard
        with one ``{% if active_tab == X %}`` block per tab) the server's
        positional patch paths over-counted the client's children (index N vs
        a marker-less DOM) and every subsequent event fell back to
        ``html_recovery``.

        A plain render runs the Rust port of these rules
        (``djust_core::html_whitespace::strip_comments_and_whitespace``),
        detached from the interpreter; a render carrying provenance, and the
        few inputs the port declines, run the Python reference below
        (:meth:`_strip_comments_and_whitespace_py`). The two are held to
        identical bytes by ``tests/unit/test_egress_normalizer_rust_parity.py``.
        """
        from djust._internal.render.render_provenance import RenderedHTML

        if not isinstance(html, RenderedHTML):
            from .._rust import strip_html_comments_and_whitespace

            stripped = strip_html_comments_and_whitespace(html)
            if stripped is not None:
                return stripped
        return self._strip_comments_and_whitespace_py(html)

    def _strip_comments_and_whitespace_py(self, html: str) -> str:
        """The Python reference of :meth:`_strip_comments_and_whitespace`.

        Runs for provenance-tracking renders and the inputs the Rust port
        declines; the parity test compares the two over its corpus.
        """
        from djust._internal.render.render_provenance import sub, collapse, fold, RenderedHTML

        if isinstance(html, RenderedHTML):
            # Authenticated-root pages need both root and binding provenance,
            # already filtered by the template renderer. Ordinary pages retain
            # the smaller lazy-only projection used by this hot path.
            rust_view = getattr(self, "_rust_view", None)
            authenticated = (
                getattr(self, "_prepared_authenticated_page_root", False)
                or getattr(self, "_prepared_authenticated_partial_root", False)
                or getattr(rust_view, "authenticated_partial_root", lambda: False)()
            )
            if not authenticated:
                from .._rust import lazy_authority_spans

                spans = tuple(lazy_authority_spans(html, list(html.spans)))
                if not spans:
                    return RenderedHTML(self._strip_comments_and_whitespace(str(html)))
                html = RenderedHTML(html, spans, html.held, html.origins)

        from djust._internal.render.render_provenance import join

        is_rendered = isinstance(html, RenderedHTML)

        def cat(parts: List[str]) -> str:
            return join(parts) if is_rendered else "".join(parts)

        # Page text spelling the placeholder core is escaped for the pass, so
        # a value such as ``__PRESERVED_BLOCK_0__`` is never mistaken for a
        # placeholder (and replaced with the page's first <script>).
        escaped = _MARKER_CORE in html
        if escaped:
            html = sub(re.escape(_MARKER_CORE), _MARKER_CORE_ESCAPED, html)

        preserved_blocks: list[str] = []

        def preserve_block(match: "re.Match[str]") -> str:
            preserved_blocks.append(html[match.start() : match.end()])
            token = f"__PRESERVED_BLOCK_{len(preserved_blocks) - 1}__"
            from djust._internal.render.render_provenance import RenderedHTML

            if isinstance(html, RenderedHTML):
                return RenderedHTML(token, held=((0, len(token), preserved_blocks[-1]),))
            return token

        # #1927: <script> and <style> are RAW-TEXT, whitespace-preserving
        # elements in the Rust VDOM parser (crates/djust_vdom/src/parser.rs:475),
        # and this normalizer exists to match Rust parser behavior. Their bodies
        # (JS / CSS) carry significant newlines — collapsing them breaks `//`
        # line comments in scripts (the whole single-lined body gets commented
        # out) and can corrupt CSS — so preserve them verbatim, exactly as the
        # Rust parser does. They are raw-text per the HTML spec (`<` inside is
        # literal, no nesting), so the non-greedy `.*?</tag>` match to the first
        # close tag is correct.
        #
        # CRITICAL ORDERING: extract <script>/<style> BEFORE the HTML-comment
        # strip below. A token that LOOKS like an HTML comment inside a raw-text
        # body (e.g. `var s = '<!-- x -->'` in JS, or `/* <!-- */` in CSS) is
        # literal text, NOT a comment — stripping it would corrupt the script.
        # Hiding raw-text blocks behind placeholders first makes the
        # comment-strip pass see only real markup comments. (pre/code/textarea
        # are NOT raw-text — a real `<!-- -->` inside them is a genuine comment
        # and is stripped as before, so they stay extracted AFTER the strip.)
        # End-tag patterns use ``</tag[^>]*>`` (not ``</tag>``): per the HTML5
        # tokenizer an end tag closes on ``</tag`` followed by whitespace, ``/``,
        # bogus attributes, or ``>`` — so ``</script >``, ``</script\n>`` and even
        # ``</script bar>`` all close a <script> in a browser. A bare ``</script>``
        # (or ``</script\s*>``) misses those forms, so the block isn't preserved
        # and the comment-strip below corrupts the JS/CSS body — CodeQL flags it
        # as ``py/bad-tag-filter`` (#2482). ``[^>]*`` matches every closing form.
        html = sub(
            r"<script[^>]*>.*?</script[^>]*>", preserve_block, html, flags=re.DOTALL | re.IGNORECASE
        )
        html = sub(
            r"<style[^>]*>.*?</style[^>]*>", preserve_block, html, flags=re.DOTALL | re.IGNORECASE
        )

        # Remove HTML comments — but NOT dj-if boundary markers (#1678). The
        # negative lookahead skips comments whose body is ``dj-if …`` or
        # ``/dj-if`` so they survive; all other comments are stripped.
        parts: List[str] = []
        joins: List[int] = []
        cursor = kept = 0
        for comment in _COMMENT_RE.finditer(html):
            piece = html[cursor : comment.start()]
            parts.append(piece)
            kept += len(piece)
            joins.append(kept)
            cursor = comment.end()
        if joins:
            parts.append(html[cursor:])
            html = _escape_joined_markers(cat(parts), joins, cat)

        # Preserve whitespace inside <pre>, <code>, and <textarea> tags
        html = sub(
            r"<pre[^>]*>.*?</pre[^>]*>", preserve_block, html, flags=re.DOTALL | re.IGNORECASE
        )
        html = sub(
            r"<code[^>]*>.*?</code[^>]*>", preserve_block, html, flags=re.DOTALL | re.IGNORECASE
        )
        html = sub(
            r"<textarea[^>]*>.*?</textarea[^>]*>",
            preserve_block,
            html,
            flags=re.DOTALL | re.IGNORECASE,
        )

        # Normalize whitespace: fold every run of HTML whitespace inside markup,
        # and every whitespace-only text run, to one space (#2999: HTML
        # whitespace only — NBSP and other Unicode spaces are content). Text
        # that has content keeps its whitespace: Django renders it verbatim and
        # the Rust VDOM parser keeps it verbatim, so folding it made a
        # `white-space: pre-wrap` text lose its line feeds on an HTTP load
        # while the same text patched in over the socket kept them.
        html = fold(html)

        # Then drop the space between two tags — and around/between preserved
        # blocks (#1737), whose placeholders hide their ``<`` — unless it sits
        # between two inline-level siblings, where it is the space between two
        # words (#2999: ``<b>A</b> <i>B</i>`` must not read "AB"). This is the
        # Rust parser's rule (``build_children`` in
        # ``crates/djust_vdom/src/parser.rs``): whitespace-only text is dropped
        # unless its nearest neighbour on each side is text or an inline-level
        # element, in which case it is kept as one ``" "`` node. The
        # placeholder cases matter for ``</strong> <code>`` — the ``<code>``
        # block is a placeholder here. Whitespace INSIDE a preserved block is
        # untouched (it's hidden behind the placeholder and restored verbatim
        # below), and whitespace adjacent to actual TEXT (e.g.
        # ``before <pre>``) is part of that text node and is left alone.
        # The decision lives in Rust, next to the parser's own rule
        # (djust_core::html_whitespace), so the two can't drift.

        block_tags = []
        for block in preserved_blocks:
            m = _BLOCK_TAG_RE.match(block)
            block_tags.append(m.group(1).lower() if m else "")
        html = collapse(html, block_tags)

        # Restore preserved blocks, each verbatim — including the ones a later
        # block swallowed (a <script> inside a <pre> is hidden first, so the
        # <pre> block holds its placeholder): expand those recursively. Only
        # the normalizer's own placeholders are left unescaped at this point.
        from djust._internal.render.render_provenance import restore_preserved

        if isinstance(html, RenderedHTML):
            html = restore_preserved(html)
        else:

            def expand(text: str) -> str:
                return _PLACEHOLDER_RE.sub(
                    lambda m: (
                        expand(preserved_blocks[int(m.group(1))])
                        if int(m.group(1)) < len(preserved_blocks)
                        else m.group(0)
                    ),
                    text,
                )

            html = expand(html)
        if _MARKER_CORE_ESCAPED in html:
            html = html.replace(_MARKER_CORE_ESCAPED, _MARKER_CORE)
        return html

    async def arender_chunks(
        self,
        full_html: str,
        emitter: "ChunkEmitter",
    ) -> None:
        """Async-generator producer that pushes shell-then-body chunks.

        PR-A foundation for v0.9.0 streaming (ADR-015). Replaces the
        synchronous regex-after-render path used by Phase 1
        (:meth:`_split_for_streaming` + :meth:`RequestMixin._make_streaming_response`)
        with a real async iterator. ``await asyncio.sleep(0)`` is used
        between chunks to yield control to the ASGI event loop so the
        shell can flush to the wire before the body chunks arrive at the
        consumer.

        Chunk schedule (4 yields when the page has a full document
        wrapper, fewer for fragment templates):

        1. ``shell_open`` — everything before ``<div dj-root>``
           (``<!DOCTYPE>``, ``<head>``, ``<body>`` open, top chrome).
        2. ``body_open`` — the ``<div dj-root>`` opening tag itself.
        3. ``body_content`` — the children of ``<div dj-root>``.
        4. ``body_close`` — ``</div>`` + ``</body></html>`` + trailing.

        The 4-chunk shape is invariant when ``<div dj-root>`` is present
        (covered by ``test_minimum_chunk_count_with_dj_root``). Templates
        without a ``<div dj-root>`` (raw fragments) yield a single chunk
        equivalent to the non-streaming path.

        Each yield routes through :meth:`ChunkEmitter.emit` so backpressure
        applies. When the emitter is cancelled
        (:meth:`ChunkEmitter.cancel`), :class:`~djust.http_streaming.ChunkEmitterCancelled`
        propagates out and the generator returns cleanly.

        :param full_html: Fully-rendered HTML string from
            :meth:`render_full_template` (post-injection of client script,
            handler metadata, ``dj-view`` attribute).
        :param emitter: Per-request :class:`ChunkEmitter` that this
            coroutine pushes chunks through. The chunks then flow out
            via ``emitter.__aiter__`` to the consumer (typically the
            ``StreamingHttpResponse`` async iterator wired in
            :meth:`RequestMixin.aget`).
        :returns: ``None``. This is a coroutine, not an async generator —
            chunks are delivered exclusively via ``emitter.emit()``.
        """
        from .._rust import root_element_span
        from ..http_streaming import ChunkEmitterCancelled

        # The dj-root element (dj-root only: a dj-view-only page streams as one
        # chunk) and its balancing close tag, from the one rendered-HTML root
        # locator (#3031). Script/style/comment raw text is skipped (#2663),
        # so the chunk boundary is the root's close tag, not the </body>.
        span = root_element_span(full_html, with_view=False)
        if span is None:
            # No dj-root wrapper: fragment template. Single-chunk fallback.
            try:
                await emitter.emit(full_html.encode("utf-8"))
            except ChunkEmitterCancelled:
                logger.debug("arender_chunks: cancelled during fragment emit")
            return

        dj_root_open_start, dj_root_open_end, close_start, _close_end = span
        if close_start is None:
            # Malformed HTML (no closing </div> for dj-root). Fall back to
            # a single chunk so we never produce broken output.
            try:
                await emitter.emit(full_html.encode("utf-8"))
            except ChunkEmitterCancelled:
                logger.debug("arender_chunks: cancelled during fallback emit")
            return

        # Slice the four pieces.
        shell_open = full_html[:dj_root_open_start]
        body_open = full_html[dj_root_open_start:dj_root_open_end]
        body_content = full_html[dj_root_open_end:close_start]
        # body_close: from the closing </div> through end-of-document.
        body_close_chunk = full_html[close_start:]

        try:
            # 1. Shell: <!DOCTYPE>, <head>, <body>, top chrome.
            if shell_open:
                await emitter.emit(shell_open.encode("utf-8"))
            # Yield to the loop so ASGI can flush the shell over the wire
            # before we proceed. PR-B uses this same await as the boundary
            # where lazy thunks become eligible to start rendering.
            await asyncio.sleep(0)

            # 2. Body open: <div dj-root ...> opening tag.
            if body_open:
                await emitter.emit(body_open.encode("utf-8"))
            await asyncio.sleep(0)

            # 3. Body content: dj-root children.
            if body_content:
                await emitter.emit(body_content.encode("utf-8"))
            await asyncio.sleep(0)

            # 4. Body close: </div></body></html> + trailing.
            if body_close_chunk:
                await emitter.emit(body_close_chunk.encode("utf-8"))
        except ChunkEmitterCancelled:
            logger.debug("arender_chunks: cancelled mid-stream")
            return

        # 5. Lazy thunks (PR-B + PR-C, ADR-015). The body of the page
        # has already flushed; lazy ``<template id="djl-fill-X">``
        # chunks are appended after </html>. Browsers tolerate
        # post-</html> content per the HTML5 parser tree-construction
        # spec — the template element + its inline <script> activator
        # move into the implicit body and execute in order.
        #
        # PR-C: parallel render via ``asyncio.as_completed``. All
        # thunks start concurrently; chunks emerge in completion order
        # rather than registration order. Total wall-clock time =
        # max(thunk_durations) instead of sum(thunk_durations). Client-
        # side reconciliation is keyed by slot id (``data-target``) so
        # out-of-order arrival is correct by construction.
        if not emitter.thunks:
            return

        # Per-thunk wrapper returns ``(view_id, result, exc)`` so the
        # surfacing task is unambiguously identified at completion
        # time. A naive ``next(t for t in task_to_id if t.done() and
        # t.exception() ...)`` recovery returns the FIRST done-with-
        # exception task — on multi-failure that attributes the wrong
        # view_id. Wrapping packages the identity at thunk-start time.
        async def _wrap(view_id: str, thunk_fn: Any) -> Tuple[str, Any, Optional[Exception]]:
            try:
                result = await thunk_fn()
            except asyncio.CancelledError:
                # Re-raise so as_completed sees the cancellation
                # propagate; otherwise the wrapped task swallows the
                # cancel signal and the caller can't tell.
                raise
            except ChunkEmitterCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 — captured for logging
                return (view_id, None, exc)
            return (view_id, result, None)

        thunk_tasks = [
            asyncio.ensure_future(_wrap(view_id, thunk_fn)) for view_id, thunk_fn in emitter.thunks
        ]

        def _cancel_pending() -> None:
            for task in thunk_tasks:
                if not task.done():
                    task.cancel()

        async def _drain_iterator(it: Any) -> None:
            """Drain a partially-consumed ``asyncio.as_completed``
            iterator so its internally-queued ``_wait_for_one``
            coroutines are awaited and don't trigger
            ``RuntimeWarning: coroutine '_wait_for_one' was never
            awaited`` (#1153).

            CPython's ``asyncio.as_completed`` is a generator that
            yields one ``_wait_for_one()`` coroutine per pending
            task. When we ``return`` mid-loop after an
            ``emitter.cancelled`` check, Python's for-protocol has
            ALREADY pulled the next coroutine via ``next()`` into
            ``completed`` — and any further pending coroutines the
            generator would have produced get discarded along with
            the generator itself.

            ``task.cancel()`` only schedules cancellation; it doesn't
            unblock ``_wait_for_one``'s ``done.get()`` from the
            ``as_completed`` queue. We need to keep iterating + await
            each remaining coroutine so the queue drains. Cancelled
            tasks raise ``CancelledError`` from ``f.result()`` inside
            ``_wait_for_one``; we swallow those, since the cancellation
            was self-inflicted via ``_cancel_pending``.
            """
            for remaining in it:
                try:
                    await remaining
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    # Swallow — we cancelled these tasks ourselves.
                    pass

        as_completed_iter = asyncio.as_completed(thunk_tasks)
        try:
            for completed in as_completed_iter:
                if emitter.cancelled:
                    _cancel_pending()
                    # Drain ``completed`` (already pulled by for-protocol)
                    # plus any further coroutines the iterator would
                    # produce, so no ``_wait_for_one`` is GC'd unawaited.
                    try:
                        await completed
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001
                        pass
                    await _drain_iterator(as_completed_iter)
                    return
                try:
                    view_id, chunk_bytes, exc = await completed
                except ChunkEmitterCancelled:
                    raise
                except asyncio.CancelledError:
                    # Suppressing CancelledError is safe HERE because
                    # this is an INNER thunk task being cancelled by
                    # ``_cancel_pending`` (in response to the outer
                    # emitter cancel). The outer ``arender_chunks``
                    # coroutine's own cancellation propagates via the
                    # next iteration's ``emitter.cancelled`` check and
                    # then the outer ``except ChunkEmitterCancelled``
                    # branch. Re-raising here would short-circuit that.
                    continue
                if exc is not None:
                    from djust._internal.exposure.diagnostics import log_failure_for

                    log_failure_for(
                        logger,
                        (self,),
                        exc,
                        "arender_chunks: lazy thunk raised for view_id=%s; "
                        "thunks should catch + emit error envelope themselves",
                        view_id,
                        traceback=True,
                    )
                    continue
                if chunk_bytes is None:
                    continue
                if not isinstance(chunk_bytes, (bytes, bytearray)):
                    chunk_bytes = chunk_bytes.encode("utf-8")
                await emitter.emit(chunk_bytes)
                # Yield between fills so each chunk has a chance to
                # leave the wire before the next completed task is
                # picked up.
                await asyncio.sleep(0)
        except ChunkEmitterCancelled:
            _cancel_pending()
            await _drain_iterator(as_completed_iter)
            logger.debug("arender_chunks: cancelled during lazy phase")
            return
        finally:
            # Defensive — cancel + drain any remaining pending tasks so
            # we don't leak ``coroutine '_wait_for_one' was never
            # awaited`` warnings on paths that bypass the explicit
            # cancellation branches above (e.g. the emit call raising
            # something we don't catch). ``_cancel_pending`` is
            # idempotent; ``_drain_iterator`` is a no-op once the
            # generator is exhausted.
            _cancel_pending()
            try:
                await _drain_iterator(as_completed_iter)
            except Exception:  # noqa: BLE001
                # Best-effort drain — never raise from finally.
                pass

    def _split_for_streaming(self, full_html: str) -> Tuple[str, str, str]:
        """Split rendered HTML into ``(shell_open, main_content, shell_close)``.

        .. deprecated:: 0.9.0
            This synchronous splitter is the Phase 1 (v0.6.1) regex-split-
            after-render path. PR-A introduces :meth:`arender_chunks`, an
            async generator that yields the same chunks with
            ``await asyncio.sleep(0)`` boundaries between them so the
            shell flushes over the ASGI socket before the body bytes are
            queued. This sync helper is retained for the WSGI fallback in
            :meth:`RequestMixin._make_streaming_response`.

        Used by :meth:`_make_streaming_response` to flush the page shell to
        the browser before the main LiveView body is written. The browser
        begins parsing ``<head>`` and loading CSS/JS as soon as the first
        chunk arrives, competitive with Next.js ``renderToPipeableStream``.

        Split boundaries:

        - ``shell_open`` — everything before the outermost ``<div dj-root>``.
        - ``main_content`` — the ``<div dj-root>...</div>`` block plus any
          markup between that closing div and the closing ``</body>``.
        - ``shell_close`` — ``</body></html>`` + any trailing markup.

        Edge cases:

        - HTML without a ``<div dj-root>`` (e.g. a minimal template without
          a document wrapper) returns ``(full_html, "", "")`` so streaming
          falls back to a single-chunk response equivalent to the
          non-streaming path.
        - HTML with a ``<div dj-root>`` but no ``</body>`` returns
          ``(shell_open, main_content, "")`` — the main chunk runs to the
          end of the document.

        The ``dj-root`` match is case-insensitive, precise (hyphenated
        suffixes like ``dj-root-other`` do NOT match), and the
        ``</body>`` match tolerates trailing whitespace (``</body >``).
        ``</body>`` tokens appearing as literal string content inside a
        ``<script>...</script>`` block are skipped so they don't create
        a false split boundary.

        :param full_html: Fully-rendered HTML as returned by
            :meth:`render` / the GET handler.
        :returns: Three-tuple of string chunks that, when concatenated,
            equal ``full_html``.
        """
        from .._rust import root_element_span

        span = root_element_span(full_html, with_view=False)
        if span is None:
            return full_html, "", ""

        dj_root_start = span[0]

        # Mask the raw-text regions (script/style bodies, comments), preserving
        # string length via NUL fill, so a literal "</body>" inside a JS string
        # doesn't get picked up as the real body close. Search the masked
        # tail, then translate the hit position back into the original string.
        # #3019: this used its own ``<script\b[^>]*>.*?</script[^>]*>`` mask,
        # which took 22 s on 32 000 unclosed ``<script>`` tags; the shared
        # masker is linear (an unterminated region runs to the end, as in the
        # HTML tokenizer).
        tail = full_html[dj_root_start:]
        masked_tail = _mask_raw_text(tail)
        body_close = _BODY_CLOSE_RE.search(masked_tail)
        if not body_close:
            return full_html[:dj_root_start], full_html[dj_root_start:], ""

        abs_close = dj_root_start + body_close.start()
        shell_open = full_html[:dj_root_start]
        main_content = full_html[dj_root_start:abs_close]
        shell_close = full_html[abs_close:]
        return shell_open, main_content, shell_close

    def _extract_liveview_content(self, html: str) -> str:
        """
        Extract the inner content of [dj-root] from full HTML.

        This ensures the HTML sent over WebSocket matches what the client expects:
        just the content to insert into the existing [dj-root] container.

        Falls back to [dj-view] if [dj-root] is not present, since dj-root
        is auto-inferred from dj-view (see PR #297). The whole ``html`` when
        there is no root or its close tag is missing.

        The rendered-HTML root locator is Rust (``djust._rust``, #3031): it
        runs on every mount and full render, and the Python mask it replaced
        was about half of a mount's CPU on a 300-row page.
        """
        from .._rust import root_content_range

        span = root_content_range(html)
        if span is None:
            return html
        return html[span[0] : span[1]]

    def _extract_liveview_root_with_wrapper(self, template: str) -> str:
        """
        Extract the <div dj-root>...</div> section from a template (WITH the wrapper div).

        Falls back to [dj-view] if [dj-root] is not present, since dj-root
        is auto-inferred from dj-view (see PR #297). A ``<div dj-root>``
        inside a Django template comment is not the root (#3187).
        """
        masked = _mask_template_comments(template)
        opening_match = _search_dj_root_open(masked, _DJ_ROOT_RE, _DJ_VIEW_RE)

        if not opening_match:
            return self._retain_root_partial_definitions(template, template, 0, len(template))

        start_pos = opening_match.start()

        result = _find_root_close(masked, opening_match)
        if result[1] is not None:
            end_pos = result[1]
            root = template[start_pos:end_pos]
            return self._retain_root_partial_definitions(template, root, start_pos, end_pos)
        return template

    def _retain_root_partial_definitions(
        self, source: str, root: str, root_start: int, root_end: int
    ) -> str:
        """Keep authored Django 6 partials needed after discarding page layout.

        Only source parsed by the Rust template engine can contribute a
        definition. Outside inline definitions become non-inline so extracting
        the root cannot create extra DOM output. A definition surrounding the
        root cannot safely be split, so reject it instead of changing its
        execution semantics or broadening the live DOM to the page layout.
        """
        import django

        if django.VERSION < (6, 0) or not re.search(r"{%\s*partialdef\s+", source):
            return root

        from django.template.base import DebugLexer
        from djust._rust import compile_template

        with library_render_scope():
            compiled = compile_template(
                source, getattr(self, "template_name", None), return_template=True
            )
        spans = compiled._partial_spans()
        encoded = source.encode("utf-8")
        definitions = []
        for span in spans.values():
            if span is None:
                continue
            start = len(encoded[: span[0]].decode("utf-8"))
            end = len(encoded[: span[1]].decode("utf-8"))
            if root_start <= start and end <= root_end:
                continue
            if start < root_end and end > root_start:
                if getattr(self, "_authenticated_partial_root", False):
                    return self._authenticated_template_source or source
                from django.core.exceptions import ImproperlyConfigured

                raise ImproperlyConfigured(
                    "A LiveView root cannot be inside a Django template partial definition. "
                    "Move dj-root outside the partial so extraction cannot change whether "
                    "the partial renders or discard its invocation context."
                )
            definitions.append((start, end))

        if not re.search(r"{%\s*partial(?:def)?\s+", root):
            return root

        prefixes = []
        covered_until = -1
        for start, end in sorted(definitions, key=lambda pair: (pair[0], -pair[1])):
            if end <= covered_until:
                continue  # Nested definition is already part of its outer body.
            original = source[start:end]
            opening = DebugLexer(original).tokenize()[0]
            bits = opening.split_contents()
            # The compiled parser already validated tag grammar and name.
            prefixes.append("{% partialdef " + bits[1] + " %}" + original[opening.position[1] :])
            covered_until = end
        retained = "".join(prefixes) + root
        template_name = getattr(self, "template_name", None)
        if template_name:
            from djust._rust import resolve_relative_template_includes

            retained = resolve_relative_template_includes(retained, template_name)
        return retained

    def _extract_liveview_template_content(self, template: str) -> str:
        """
        Extract the innerHTML of [dj-root] from a TEMPLATE (not rendered HTML).

        Falls back to [dj-view] if [dj-root] is not present. Django template
        comments are skipped (#3187).
        """
        masked = _mask_template_comments(template)
        opening_match = _search_dj_root_open(masked, _DJ_ROOT_RE, _DJ_VIEW_RE)

        if not opening_match:
            return template

        start_pos = opening_match.end()

        result = _find_root_close(masked, opening_match)
        if result[0] is not None:
            return template[start_pos : result[0]]
        return template

    @staticmethod
    def _find_closing_div_pos(
        template: str, inner_start: int
    ) -> "tuple[int, int] | tuple[None, None]":
        """Find the ``</div>`` that closes the div opened just before
        ``inner_start``. The ``div`` case of :meth:`_find_closing_tag_pos`."""
        return TemplateMixin._find_closing_tag_pos(template, inner_start, "div")

    @staticmethod
    def _find_closing_tag_pos(
        template: str, inner_start: int, tag: str
    ) -> "tuple[int, int] | tuple[None, None]":
        """
        Find the ``</tag>`` that closes the ``<tag>`` opened just before
        inner_start, balancing nested elements of the SAME name (#2892 — the
        root may be any element, not only a ``<div>``).

        Returns (close_start, close_end) or (None, None) if not found.

        Handles Django {% if/else/elif/endif %} branching correctly: when
        {% else %} or {% elif %} is encountered, depth is restored to what
        it was at the matching {% if %}, so mutually-exclusive branches that
        each open a <div> are counted only once.
        """
        # #2663/#3054: scan a token-masked copy. ``<script>``/``<style>`` bodies
        # and HTML comments are text, so a ``<div`` or ``</div>`` inside them
        # must not move the depth counter. The mask is length-preserving, so
        # every offset computed below indexes the caller's ``template``.
        template = _mask_for_root_search(template)

        # Pre-scan for if/elif/else/endif tags in the region being searched.
        # A tag inside ``{% verbatim %}`` (literal text) or ``{% comment %}`` /
        # ``{# #}`` (renders nothing) is not a branch (#4122).
        flow_tags = [
            (start, end, kind)
            for start, end, kind in _template_flow_tags(template)
            if start >= inner_start
        ]

        # The name must end at a tag boundary: ``<section-x>`` (a custom
        # element) is not a ``<section>``. ``<div\b`` alone matched
        # ``<div-foo>``. ``{`` is a boundary too, so ``<div{{ attrs }}>`` /
        # ``<div{% if x %} ...>`` in template SOURCE still count as opens.
        open_re, close_re = _open_close_res(tag)

        # One frame per open ``{% if %}``: the depth at the ``if`` (restored at
        # each ``elif``/``else``), whether the block has an ``else``, and for
        # each branch so far whether it closed the root.
        branch_stack: list[list[Any]] = []
        depth = 1
        pos = inner_start
        # The first close skipped because it sat inside a branch (#4122).
        first_skipped: "tuple[int, int] | None" = None

        while depth > 0 and pos < len(template):
            open_match = open_re.search(template, pos)
            # Tolerate whitespace before '>' (``</div >`` / ``</div\n>``). A
            # plain ``</div>`` missed those, over-counting depth so the close
            # was never found — the close-side twin of the #1749 open-side
            # under-count. ``close_match.end()`` consumes the full tag incl.
            # trailing whitespace, so splice points stay correct. (#1751)
            close_match = close_re.search(template, pos)
            close_pos = close_match.start() if close_match else len(template)
            open_pos = open_match.start() if open_match else float("inf")
            next_pos = min(open_pos, close_pos)  # type: ignore[type-var]

            # Process any flow-control tags that fall before the next div tag.
            pending = [(ts, te, tt) for ts, te, tt in flow_tags if pos <= ts < next_pos]
            if pending:
                ts, te, tag_type = pending[0]
                if tag_type == "if":
                    branch_stack.append([depth, False, [False], ts])
                elif tag_type in ("else", "elif"):
                    if branch_stack:
                        frame = branch_stack[-1]
                        depth = frame[0]  # undo this branch's depth changes
                        frame[1] = frame[1] or tag_type == "else"
                        frame[2].append(False)
                elif tag_type == "endif":
                    if branch_stack:
                        frame = branch_stack.pop()
                        if frame[1] and all(frame[2]):
                            # Every branch closes the root, so no single close
                            # tag ends it: the root would be the whole
                            # if-block, which the extraction cannot slice.
                            from django.template import TemplateSyntaxError

                            raise TemplateSyntaxError(
                                "The LiveView root <%s> is closed inside every branch of an "
                                "{%% if %%} (line %d) instead of once after the {%% endif %%}. "
                                "Close the root element once, outside the {%% if %%}."
                                % (tag, template.count("\n", 0, frame[3]) + 1)
                            )
                pos = te
                continue

            if close_match is None:
                break

            if open_pos < close_pos:
                depth += 1
                # open_pos < close_pos (an int) implies open_pos is the real
                # int match position, never the float("inf") sentinel.
                pos = int(open_pos) + 1 + len(tag)
            else:
                if depth == 1 and branch_stack:
                    # The root opened outside every ``{% if %}`` the scan is
                    # in, so its close is not inside one: this ``</tag>``
                    # closes an element an earlier branch opened and a
                    # sibling ``{% else %}`` reset (#4122, a wrapper opened in
                    # one if/else and closed in another). Remembered, so a
                    # root that only ever closes in a branch still ends there.
                    branch_stack[-1][2][-1] = True
                    if first_skipped is None:
                        first_skipped = (close_pos, close_match.end())
                    pos = close_match.end()
                    continue
                depth -= 1
                if depth == 0:
                    return close_pos, close_match.end()
                pos = close_match.end()

        if first_skipped is not None:
            return first_skipped
        return None, None

    def _strip_liveview_root_in_html(self, html: str) -> str:
        """
        Strip comments and whitespace from [dj-root] div in full HTML page.

        Falls back to [dj-view] if [dj-root] is not present.
        """
        from .._rust import root_element_span

        span = root_element_span(html)
        if span is None or span[3] is None:
            return html
        start_pos, close_end = span[0], span[3]
        liveview_div = html[start_pos:close_end]
        stripped_div = self._strip_comments_and_whitespace(liveview_div)
        return html[:start_pos] + stripped_div + html[close_end:]

    @reconcile_child_render(whole_page=True)
    @recorded_render
    @_render_step
    def render_full_template(
        self,
        request: Optional["HttpRequest"] = None,
        serialized_context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Render the full template including base template inheritance.
        Used for initial GET requests when using template inheritance.

        Architecture (post-#1370 fix): the page shell (DOCTYPE, head, nav,
        footer — everything from ``{% extends %}``) is rendered by a temporary
        Rust renderer from ``self._full_template``. The ``dj-root`` portion
        is then REPLACED with the output of ``self._rust_view.render()`` —
        the SAME instance the WS path uses. This guarantees marker IDs match
        between the initial HTTP-rendered DOM and subsequent WS diffs.

        Args:
            request: HTTP request object
            serialized_context: Optional pre-serialized context dict

        Returns the complete HTML document (DOCTYPE, html, head, body, etc.)
        """
        # #1784: register self as the active parent view for the duration of
        # this render so an embedded ``{% live_render ... %}`` tag can find its
        # parent during the Rust shell/dj-root render. The Rust engine renders
        # from a JSON-serialized context that structurally cannot carry the
        # live ``LiveView`` object, so without this thread-local the tag raised
        # ``TemplateSyntaxError`` ("no parent view in the current render
        # context") and the initial HTTP GET 500'd. The context manager
        # save/restores so it never leaks across requests/threads, even on
        # error.
        from ..templatetags.live_tags import active_parent_view

        with active_parent_view(self):
            return self._render_full_template_inner(request, serialized_context)

    def _render_full_template_inner(
        self,
        request: Optional["HttpRequest"] = None,
        serialized_context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Body of :meth:`render_full_template`. Split out so the
        active-parent-view thread-local (#1784) wraps the entire render in a
        ``with`` block without indenting the whole method."""
        if hasattr(self, "_full_template") and self._full_template:
            # --- Step 1: Render the dj-root content via self._rust_view ---
            # This is the SAME instance the WS path will use for diffing,
            # so marker IDs (if-<8hex>-N) are guaranteed to match.
            # IMPORTANT: do NOT inject handler metadata here — it appends a
            # <script> element that the VDOM doesn't know about, which shifts
            # child indices and breaks path-based patch resolution (#1370).
            # Handler metadata is injected into the page shell (step 3) AFTER
            # the dj-root replacement, so it lives OUTSIDE the diffed subtree.
            self._initialize_rust_view(request)
            self._sync_state_to_rust()
            if getattr(self._rust_view, "potential_authenticated_partial_root", lambda: False)():
                # Prepare page, selected root and pending VDOM from one template
                # evaluation. A stateful include selector must not be read again
                # between the delivered page and its future diff baseline.
                from djust._internal.render.render_provenance import RenderedHTML
                from djust._internal.state.lazy_containers import register_lazy_containers

                self._pending_authenticated_page = False
                self._prepared_authenticated_partial_root = False
                self._prepared_authenticated_page_root = False
                with library_render_scope():
                    rendered, spans, origins, root_range = (
                        self._rust_view.prepare_authenticated_page()
                    )
                page = RenderedHTML(
                    rendered,
                    tuple(spans),
                    origins=tuple(origins),
                    root_spans=tuple(self._rust_view.prepared_page_root_spans()),
                )
                self._pending_authenticated_page = True
                self._prepared_authenticated_partial_root = root_range is not None
                self._prepared_authenticated_page_root = self._rust_view.prepared_page_has_root()
                if root_range is not None:
                    start, end = (page.char_offset(offset) for offset in root_range)
                    root = page[start:end]
                    root = self._strip_comments_and_whitespace(root)
                    rendered_page = page[:start] + root + page[end:]
                else:
                    rendered_page = page
                    from .._rust import root_element_span

                    ordinary_span = root_element_span(rendered_page)
                    if ordinary_span is None:
                        self._warn_unmatched_root(rendered_page, found=False)
                    elif ordinary_span[3] is None:
                        self._warn_unmatched_root(rendered_page, found=True)
                    else:
                        start, end = ordinary_span[0], ordinary_span[3]
                        root = self._strip_comments_and_whitespace(rendered_page[start:end])
                        rendered_page = rendered_page[:start] + root + rendered_page[end:]
                rendered_page = register_lazy_containers(self, request, rendered_page)
                rendered_page = self._inject_handler_metadata(rendered_page, request=request)
                if request is None:
                    self._rust_view.commit_authenticated_page()
                    self._pending_authenticated_page = False
                    self._record_dj_model_fields_from_rust(self._rust_view)
                return rendered_page
            with library_render_scope():
                from djust._internal.render.render_provenance import render_html

                page_root, full = _page_root_render(self), self._full_template
                liveview_html = render_html(self._rust_view, full, page_root=page_root)
            # Record the dj-model auto-allowlist (CWE-915 mass-assignment
            # guard): the template's dj-model bindings (template text only)
            # that this view's current state renders.
            self._record_dj_model_fields_from_rust(self._rust_view)

            # #1737: normalize the rendered dj-root so the initial-GET output
            # is structurally identical to the first WS frame. The WS path
            # (``render_with_diff`` → Rust ``render_with_diff()``) applies an
            # additional whitespace pass that plain Rust ``render()`` does NOT
            # — e.g. the single spaces a normalized template keeps around
            # ``{% if %}`` tags survive ``render()`` as ``> <!--dj-if--> <``
            # but are collapsed to ``><!--dj-if-->`` by ``render_with_diff()``.
            # Applying the SAME ``_strip_comments_and_whitespace()`` the
            # template path uses (get_template():154/172/184) converges the
            # two: ``dj-if`` boundary markers are preserved (negative
            # lookahead in the normalizer), ``<pre>``/``<code>``/``<textarea>``
            # whitespace is preserved, and the only residual difference is the
            # dj-id attrs the client stamps onto the prerender DOM (#1610).
            liveview_html = self._strip_comments_and_whitespace(liveview_html)

            # --- Step 2: Render the page shell from _full_template ---
            from djust._rust import RustLiveView

            template_dirs = get_template_dirs()
            # #4397: the shell renders without the root where the template
            # allows it (``_shell_without_root``); the root goes in at the marker.
            shell_source = None
            if not self._rust_view.authenticated_partial_root():
                shell_source = _shell_without_root(self._full_template)
                child_source = getattr(self, "_shell_child_source", None)
                if (
                    shell_source is None
                    and child_source
                    and _EXTENDS_STUB_RE.match(self._full_template)
                ):
                    # #4408: an ``{% extends %}`` page; its root is in the child.
                    shell_source = _child_shell_without_root(child_source)
            temp_rust = RustLiveView(shell_source or self._full_template, template_dirs)
            if self._rust_view.authenticated_partial_root():
                temp_rust.set_template_origin(
                    getattr(self, "_authenticated_partial_root_origin", None)
                )

            from ..serialization import normalize_django_value, without_form_values
            from ..mixins.rust_bridge import _collect_safe_keys

            context_for_sidecar: Optional[Dict[str, Any]] = None
            if serialized_context is not None:
                # #3061: the HTTP GET passes the context WITH processor output
                # applied. Keep the non-serializable request-scoped values
                # out of the normalizer, as ``_sync_state_to_rust`` does for
                # the dj-root (#1786); they reach the shell via the sidecar.
                shell_context = _drop_request_scoped_values(self, serialized_context)
            else:
                # Same decision as the dj-root render above (#3725): a cached
                # context is read, not evaluated a second time.
                context = self._context_for_render()
                context = self._apply_context_processors(context, request)

                from django.http import HttpRequest

                # A `Component`/`LiveComponent`-specific branch used to render
                # eagerly and replace the value with `{"render": html}` here —
                # the SAME wrapper-dict shape #2503 removed from
                # `rust_bridge.py::_sync_state_to_rust`, and the identical bug:
                # `{{ c }}` on THIS page-shell path rendered the dict's Python
                # repr, not the component, because there were no remaining
                # path segments for `Context::get` to resolve past the dict it
                # hit. Caught by Stage 11 review of #2512 as a parallel-path
                # twin (#1646) — this branch was never touched by that PR.
                #
                # Removed, matching the sibling `if serialized_context is not
                # None:` branch above, which never special-cased Component at
                # all: pass the raw context straight to
                # `normalize_django_value`, whose Component-aware arm calls
                # `str(value)` (the SafeString `__str__` → `render()` chain)
                # directly. `str(value.render())` here explicitly stripped
                # the SafeString marker `render()` returns — a second,
                # independent bug this removal also closes, since
                # `normalize_django_value` preserves it.
                #
                # `.render` (the dotted spelling) resolves on this path since
                # #2589 wired the raw-Python sidecar onto `temp_rust` (below,
                # `_set_shell_sidecar`) on BOTH branches — a miss on the
                # eager dict falls through to the #2501 attribute walk, as it
                # does on the dj-root / WS render.
                shell_context = {
                    key: value
                    for key, value in _drop_request_scoped_values(self, context).items()
                    if not isinstance(value, HttpRequest)
                }
                context_for_sidecar = context

            def prepare_shell_state(names: Optional[FrozenSet[str]]) -> None:
                """Give ``temp_rust`` the state and sidecar for ``names`` (None: every name).

                #3767: a form (or a container holding one) is not state; the
                sidecar built from the same context answers for it.
                """
                current = (
                    shell_context
                    if names is None
                    else {key: value for key, value in shell_context.items() if key in names}
                )
                json_compatible_context = normalize_django_value(without_form_values(current))
                safe_keys: List[str] = []
                for key, value in json_compatible_context.items():
                    safe_keys.extend(_collect_safe_keys(value, key))
                # #3294: the shell needs the same ``csrf_token`` the dj-root gets in
                # ``_sync_state_to_rust`` (#696); no ``RequestContext`` supplies it
                # to the Rust engine, so a logout form outside the root rendered
                # without a token.
                if "csrf_token" not in json_compatible_context:
                    csrf_token = self._csrf_token_for_render(request)
                    if csrf_token is not None:
                        json_compatible_context["csrf_token"] = csrf_token
                temp_rust.update_state(json_compatible_context)
                if safe_keys:
                    temp_rust.mark_safe_keys(safe_keys)
                # #2589: the page shell gets the SAME raw-Python sidecar the
                # dj-root / WS render gets (``_sync_state_to_rust``), so
                # ``{% querystring %}`` sees ``request`` and ``{{ obj.prop }}``
                # resolves through the #2501 attribute walk here too (#1646).
                # ``build_render_sidecar`` is the shared builder the three
                # non-LiveView entries use; it protects models behind the
                # serialization floor. ``request`` is request-scoped: it rides
                # the sidecar only and never enters ``update_state``.
                self._set_shell_sidecar(
                    temp_rust, request, serialized_context, context_for_sidecar, names
                )

            # #4408: the root-less shell is given only the names its source
            # reads. The root's values (its rows) are not prepared a second
            # time for a shell that never renders them. None when the shell
            # may read any name, or renders the whole template.
            shell_names = (
                _shell_reads(
                    shell_source,
                    self.template_name if isinstance(self.template_name, str) else None,
                )
                if shell_source is not None
                else None
            )
            prepare_shell_state(shell_names)
            shell_html: str
            with library_render_scope():
                if self._rust_view.authenticated_partial_root():
                    from djust._internal.render.render_provenance import RenderedHTML

                    rendered, spans, origins, root_spans = temp_rust.render_full_root_provenance()
                    shell_html = RenderedHTML(
                        rendered, tuple(spans), origins=tuple(origins), root_spans=tuple(root_spans)
                    )
                else:
                    shell_html = render_html(temp_rust, shell_source or self._full_template)
                    if shell_source is not None and shell_html.count(_SHELL_ROOT_MARKER) != 1:
                        # The root sits in a branch not taken or in a loop:
                        # render the whole template and locate the root in it.
                        shell_source = None
                        if shell_names is not None:
                            prepare_shell_state(None)  # the whole template reads anything
                        temp_rust.update_template(self._full_template)
                        shell_html = render_html(temp_rust, self._full_template)

            # --- Step 3: Replace the ENTIRE dj-root div in the shell ---
            # liveview_html already includes its own <div dj-root>...</div>
            # wrapper (since get_template() returns the dj-root template).
            # Replace the shell's <div dj-root>...</div> ENTIRELY (opening
            # tag through closing tag) with liveview_html.
            #
            # #1737: fall back to ``dj-view`` when no literal ``dj-root``
            # attribute is present (the auto-inferred-dj-root case). Without
            # this fallback the replacement misses the root entirely and we
            # return the un-normalized ``_full_template`` shell — leaving
            # comment nodes + as-authored whitespace in the initial-GET
            # dj-root that the WS frame (``render_with_diff`` →
            # ``_strip_comments_and_whitespace`` at get_template()) has
            # already stripped. The structural mismatch is what makes the
            # client's first-hydration ``morphChildren`` rebuild the subtree
            # (visible flash). ``liveview_html`` is rendered from the SAME
            # normalized ``self._rust_view`` the WS path uses, so the
            # replaced dj-root is structurally identical to the first WS
            # frame (modulo the dj-id attrs the client stamps on, per #1610).
            from .._rust import root_element_span

            # The root element (any element, #2892) and its balancing close tag
            # (multi-line open tags #1750, ``</div >`` #1751) from the one
            # rendered-HTML root locator, so the shell, the WS frame and the
            # VDOM cannot pick different roots (#1646, #3031). ``{% %}`` left in
            # the rendered shell is text.
            if self._rust_view.authenticated_partial_root():
                from .._rust import authenticated_root_shell

                authenticated_shell = cast("RenderedHTML", shell_html)
                start_byte, end_byte = authenticated_root_shell(
                    authenticated_shell, list(authenticated_shell.root_spans)
                )
                tag_start = authenticated_shell.char_offset(start_byte)
                close_end = authenticated_shell.char_offset(end_byte)
                span: tuple[int, int | None, int | None, int | None] | None = (
                    tag_start,
                    None,
                    None,
                    close_end,
                )
            elif shell_source is not None:
                marker_at = shell_html.index(_SHELL_ROOT_MARKER)
                span = (marker_at, None, None, marker_at + len(_SHELL_ROOT_MARKER))
            else:
                span = root_element_span(shell_html)
            if span is not None:
                root_start, root_end = span[0], span[3]
                if root_end is not None:
                    result = shell_html[:root_start] + liveview_html + shell_html[root_end:]
                    from djust._internal.state.lazy_containers import register_lazy_containers

                    result = register_lazy_containers(self, request, result)
                    result = self._inject_handler_metadata(result, request=request)
                    return result

            # Fallback: no usable root in the shell. Harmless for a page with
            # no root at all; for a page that DECLARES one it means the
            # normalisation was skipped and every patch will miss (#2892) —
            # say so instead of degrading silently.
            self._warn_unmatched_root(shell_html, found=span is not None)
            from djust._internal.state.lazy_containers import register_lazy_containers

            shell_html = register_lazy_containers(self, request, shell_html)
            shell_html = self._inject_handler_metadata(shell_html, request=request)
            return shell_html
        else:
            return cast(str, self.render(request))

    @staticmethod
    def _stamp_dj_view(
        html: str, view_path: str, *, trusted: bool = False, http_only: bool = False
    ) -> str:
        """Add ``dj-view="<view_path>"`` to every real ``dj-root`` open tag that
        has no ``dj-view`` of its own, so the client knows what to mount (#2981).

        The attribute goes right after ``dj-root`` (and its value, if any), so
        the one spelling the old literal replace handled — ``<div dj-root>`` —
        still renders byte-identically as ``<div dj-root dj-view="...">``.
        Tags inside ``<script>``/``<style>`` bodies and HTML comments are text
        and are left alone (#2663). A ``<body dj-root>`` is stamped when it is the
        page's root (#3302).

        ``http_only`` also adds ``data-djust-transport="http"``: the page's view
        has no class a socket can mount (a ``@live_view`` function view), so the
        client sends its events over the HTTP fallback and opens no socket
        (#4236). A root whose author declared ``dj-view`` keeps it and still
        gets the marker, first in its tag (#4236 review N6).
        """
        from .._rust import dj_root_stamp_offsets, root_element_span

        attr = ' dj-view="%s"' % _html_escape(view_path, quote=True)
        if http_only:
            attr += ' data-djust-transport="http"'
        # Where each stamp goes, from the one rendered-HTML root locator
        # (#3031): a dj-root inside an embedded {% live_render %} child is the
        # child's, not this view's (#3155) — stamping this view's path there
        # would tell the client to mount the page a second time inside the
        # child — and `<body dj-root>` only when it IS the page's root (#3302).
        from djust._internal.render.render_provenance import RenderedHTML

        # A generated attribute is authoritative only after the caller has
        # authenticated the page root. Other output retains its own provenance.
        if trusted:
            attr = RenderedHTML(attr, root_spans=((0, len(attr.encode("utf-8"))),))
        inserts = [(at, attr) for at in dj_root_stamp_offsets(html)]
        if not inserts and http_only:
            # No root without dj-view: the page root declares its own. Mark
            # it right after its tag name; the view path stays the author's.
            span = root_element_span(html, True)
            if span is not None:
                at = span[0] + 1
                while at < len(html) and not (html[at].isspace() or html[at] in "/>"):
                    at += 1
                marker = ' data-djust-transport="http"'
                if trusted:
                    marker = RenderedHTML(marker, root_spans=((0, len(marker.encode("utf-8"))),))
                inserts.append((at, marker))
        parts: list[str] = []
        last = 0
        for insert_at, text in inserts:
            parts.append(html[last:insert_at])
            parts.append(text)
            last = insert_at
        if not parts:
            return html
        parts.append(html[last:])
        if isinstance(html, RenderedHTML):
            result = RenderedHTML("")
            for part in parts:
                result += part
            return result
        return "".join(parts)

    def _warn_unmatched_root(self, shell_html: str, found: bool) -> None:
        """Log once per view class when the page declares a dj-root/dj-view
        root that the initial-GET normalisation could not use (#2892)."""
        if not found and not _ANY_ROOT_ATTR_RE.search(_mask_raw_text(shell_html)):
            return  # No root declared: a plain fragment page, nothing to say.
        label = "%s.%s" % (
            getattr(type(self), "__module__", "?"),
            getattr(type(self), "__qualname__", "?"),
        )
        if label in _UNMATCHED_ROOT_WARNED:
            return
        _UNMATCHED_ROOT_WARNED.add(label)
        if found:
            logger.warning(
                "[LiveView] %s: the page declares a dj-root/dj-view root but its closing "
                "tag was not found. The initial render was NOT normalised to match the "
                "WebSocket frame, so patches will fail and fall back to full re-renders. "
                "Put dj-root on <body> or an element inside it, with a matching close tag "
                "(#2892).",
                label,
            )
        elif _DOCUMENT_ROOT_ATTR_RE.search(_mask_raw_text(shell_html)):
            logger.warning(
                "[LiveView] %s: the page declares dj-root/dj-view on <html> or <head>, which "
                "is not supported and is ignored: the page renders as usual, no live view is "
                "mounted and it stays a plain HTTP page. Put dj-root on <body> or an element "
                "inside it (#2892, #3302).",
                label,
            )
        else:
            logger.warning(
                "[LiveView] %s: the page declares a dj-root/dj-view root but no usable root "
                "was found (an embedded or lazy view's container is not the page's root). "
                "The initial render was NOT normalised to match the WebSocket frame (#2892).",
                label,
            )

    def _set_shell_sidecar(
        self,
        temp_rust: Any,
        request: Optional["HttpRequest"],
        serialized_context: Optional[Dict[str, Any]],
        raw_context: Optional[Dict[str, Any]],
        names: Optional[FrozenSet[str]] = None,
    ) -> None:
        """Wire the raw-Python sidecar onto the page-shell renderer (#2589).

        Source of raw objects, in precedence order: the view's pre-processor
        context (``_cached_context`` — the HTTP-GET entry normalizes models to
        dicts BEFORE passing ``serialized_context``, so the raw models live
        only there), then whatever the caller passed, then ``request``.
        ``names``, when given, are the only context names the shell reads
        (#4408); ``request`` rides along either way.
        """
        if not hasattr(temp_rust, "set_raw_py_values"):
            return
        source: Dict[str, Any] = {}
        if serialized_context is not None:
            source.update(serialized_context)
        if raw_context is not None:
            source.update(raw_context)
        cached = getattr(self, "_cached_context", None)
        if cached:
            source.update(cached)
        if names is not None:
            source = {key: value for key, value in source.items() if key in names}
        if request is not None:
            source["request"] = request
        try:
            from ..serialization import build_render_sidecar

            temp_rust.set_raw_py_values(build_render_sidecar(source))
        except Exception as exc:
            from djust._internal.exposure.diagnostics import log_failure_for

            # The sidecar is built from template-context values; a serialization
            # error can carry them into the log (ADR-038).
            log_failure_for(
                logger,
                (self,),
                exc,
                "page-shell sidecar unavailable; object attribute lookups on the shell "
                "will resolve as empty",
                level="warning",
                traceback=True,
            )

    @reconcile_child_render()
    @recorded_render
    @_render_step
    def render_with_diff(
        self,
        request: Optional["HttpRequest"] = None,
        extract_liveview_root: bool = False,
        preloaded_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, Optional[str], int]:
        """
        Render the view and compute diff from last render.

        Args:
            extract_liveview_root: If True, extract innerHTML of [dj-root]
            preloaded_context: If provided, pass to _sync_state_to_rust
                instead of calling get_context_data() again. Used by the
                async websocket path where context was already awaited.

        Returns:
            Tuple of (html, patches_json, version)
        """
        logger.debug(
            "[LiveView] render_with_diff() called (extract_liveview_root=%s)",
            extract_liveview_root,
        )
        logger.debug("[LiveView] _rust_view before init: %s", self._rust_view)

        if not extract_liveview_root and preloaded_context is None:
            from ..islands import render_alone

            alone = render_alone(self)
            if alone is not None:
                return alone

        self._initialize_rust_view(request)

        # If template is a property (dynamic), update the template
        if hasattr(self.__class__, "template") and isinstance(
            getattr(self.__class__, "template"), property
        ):
            logger.debug("[LiveView] template is a property - updating template")
            new_template = self.get_template()
            if getattr(self, "_authenticated_partial_root", False):
                new_template = self._authenticated_template_source or new_template
            self._rust_view.update_template(new_template)
            needs_root = getattr(self, "_authenticated_partial_root", False)
            if (
                needs_root
                or getattr(self._rust_view, "potential_authenticated_partial_root", lambda: False)()
            ):
                self._rust_view.set_authenticated_partial_root(needs_root)
                if needs_root:
                    self._rust_view.set_authenticated_view_path(
                        f"{getattr(type(self), '__module__', '<unknown>')}.{type(self).__name__}"
                    )
                self._rust_view.set_template_origin(
                    getattr(self, "_authenticated_partial_root_origin", None)
                    if needs_root
                    else None
                )

        logger.debug("[LiveView] _rust_view after init: %s", self._rust_view)

        # Skip sync if already done this cycle (avoids double-sync which
        # causes false-positive id() changes and defeats the text fast path).
        if not getattr(self, "_sync_done_this_cycle", False):
            self._sync_state_to_rust(preloaded_context=preloaded_context)
        else:
            logger.debug(
                "[LiveView] _sync_done_this_cycle=True — SKIPPING sync (force_full=%s)",
                getattr(self, "_force_full_html", False),
            )
        self._sync_done_this_cycle = False  # Reset for next cycle

        # ADR-019: dispatch through the renderer abstraction. ViewRuntime
        # binds ``_djust_renderer`` to the view after mount when the
        # handshake selected a non-HTML renderer (LVN-I PR-3 / runtime.py).
        # Default fallback is a fresh HtmlRenderer per render — byte-
        # identical to the pre-LVN behavior.
        from ..renderers import HtmlRenderer

        # #1784: register self as the active parent view for the duration of
        # the diff render. ``RequestMixin.get`` calls this AFTER
        # ``render_full_template`` to establish the VDOM baseline, and the Rust
        # ``render_with_diff()`` re-runs any embedded ``{% live_render %}`` tag
        # against a JSON-serialized context that cannot carry the live parent
        # view — same gap ``render_full_template`` guards (parallel-path-drift,
        # per CLAUDE.md). The context manager save/restores so the WS path
        # (which already carries a real ``view``) is unaffected and the
        # thread-local never leaks. The guard wraps the renderer-abstraction
        # call (ADR-019) so it applies to HtmlRenderer and any future renderer.
        from ..templatetags.live_tags import active_parent_view

        renderer = getattr(self, "_djust_renderer", None) or HtmlRenderer(self)
        from djust._internal.render.deferred_children import defer_root_children

        defer_children = (
            isinstance(renderer, HtmlRenderer)
            and getattr(self._rust_view, "potential_authenticated_partial_root", lambda: False)()
        )
        from djust._internal.render import deferred_html as _deferred_html
        from djust._internal.render.static_render import is_static_render

        # A WebSocket event turn sends patches only: the page HTML is
        # serialized on a later recovery, if one comes (``_deferred_html``).
        # Not for a render whose HTML is read right away (extraction), a
        # static render (no baseline to serialize later), or a renderer that
        # is not the HTML one. An owned child diff never reaches Rust's
        # ``render_with_diff``, so it is never deferred.
        set_defer = getattr(self._rust_view, "set_defer_html", None)
        defer_html = (
            set_defer is not None
            and _deferred_html.requested()
            and not extract_liveview_root
            and type(renderer) is HtmlRenderer
            and not is_static_render(self)
        )
        self.__dict__.pop(_deferred_html.DEFERRED_VERSION_ATTR, None)
        if defer_html and set_defer is not None:
            set_defer(True)
        try:
            with (
                active_parent_view(self),
                library_render_scope(),
                defer_root_children(self, defer_children),
            ):
                result = renderer.render_with_diff(
                    request=None,
                    extract_liveview_root=False,
                    preloaded_context=None,
                )
        finally:
            if defer_html and set_defer is not None:
                set_defer(False)
        html, patches_json, version = result
        if defer_html and self._rust_view.html_deferred():
            self.__dict__[_deferred_html.DEFERRED_VERSION_ATTR] = version
            from djust._internal.render.child_rendering import rendering_has_candidates

            if rendering_has_candidates():
                # Embedded children are reconciled against the markup.
                html = _deferred_html.materialize(self, html, version)
        # ``static_render`` (#3626): keep no diff baseline.
        from djust._internal.render.static_render import release_render_baseline

        release_render_baseline(self)
        from djust._internal.render.render_provenance import RenderedDiffHTML

        from ..observability.tracing import record_diff

        pending_owned = isinstance(html, RenderedDiffHTML)

        # Record the dj-model auto-allowlist (CWE-915 mass-assignment guard).
        # This is the dominant render path — HTTP-GET baseline, every WS mount,
        # and every WS event re-render all funnel through here — so the
        # allowlist tracks, on every render, the template's dj-model bindings
        # (template text only, reflecting any ``update_template`` above) that
        # the current state renders: a binding in an untaken ``{% if %}``
        # branch is not writable, and rendered data (text nodes, interpolated
        # attrs, ``|safe``) cannot add one.
        if not pending_owned:
            self._record_dj_model_fields_from_rust(self._rust_view)

        # Capture per-phase Rust timing (render, parse, diff, serialize)
        self._rust_render_timing = self._rust_view.get_render_timing()
        if type(renderer) is HtmlRenderer and not pending_owned:
            # Otherwise Rust did not diff here: its timing is an earlier render's.
            record_diff(self._rust_render_timing)
        # #3071: stop caching loops whose items change on every render.
        self._observe_loop_render_cache()

        logger.debug(
            "[LiveView] Rendered HTML length: %d chars, starts with: %s...",
            len(html),
            html[:100],
        )

        if extract_liveview_root:
            html = self._extract_liveview_content(html)
            logger.debug("[LiveView] Extracted [dj-root] content (%d chars)", len(html))

        logger.debug(
            "[LiveView] Rust returned: version=%d, patches=%s",
            version,
            "YES" if patches_json else "NO",
        )
        if not patches_json:
            logger.debug("[LiveView] NO PATCHES GENERATED!")
        else:
            from djust.config import config

            if config.get("debug_vdom", False):
                import json as json_module

                patches_list = json_module.loads(patches_json) if patches_json else []
                logger.debug("[LiveView] Generated %d patches:", len(patches_list))
                for i, patch in enumerate(patches_list[:5]):
                    patch_type = patch.get("type", "Unknown")
                    path = patch.get("path", [])

                    if patch_type == "SetAttr":
                        logger.debug(
                            "[LiveView]   Patch %d: %s '%s' = '%s' at path %s",
                            i,
                            patch_type,
                            patch.get("key"),
                            patch.get("value"),
                            path,
                        )
                    elif patch_type == "RemoveAttr":
                        logger.debug(
                            "[LiveView]   Patch %d: %s '%s' at path %s",
                            i,
                            patch_type,
                            patch.get("key"),
                            path,
                        )
                    elif patch_type == "SetText":
                        text_preview = patch.get("text", "")[:50]
                        logger.debug(
                            "[LiveView]   Patch %d: %s to '%s' at path %s",
                            i,
                            patch_type,
                            text_preview,
                            path,
                        )
                    else:
                        logger.debug("[LiveView]   Patch %d: %s", i, patch)

        # Track HTML sizes for diagnostics (used by full_html_update signal)
        self._previous_html_size = getattr(self, "_current_html_size", None)
        self._current_html_size = (
            len(html)
            if html or _deferred_html.deferred_version(self) != version
            else int((self._rust_render_timing or {}).get("html_len", 0))
        )

        # Reset temporary assigns and streams to free memory after rendering
        self._reset_temporary_assigns()

        return (html, patches_json, version)
