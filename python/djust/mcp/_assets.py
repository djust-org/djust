"""Static-asset inlining and data-URI bundling for MCP Apps (#4529).

Sandboxed MCP App iframes have an opaque origin and a default
Content-Security-Policy that blocks network fetches (``connect-src 'none'``)
while permitting ``data:`` URIs for images and media and inline ``<style>``
elements.  This module resolves relative ``/static/...`` references in
stylesheets, rendered HTML, and VDOM patch frames through Django's
``staticfiles`` finders and replaces them with bounded, MIME-allowlisted
``data:`` URIs or inline ``<style>`` blocks.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import posixpath
import re
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote

logger = logging.getLogger(__name__)

#: Maximum size in bytes of a single static file inlined as a data URI (256 KiB).
DEFAULT_MAX_INLINE_ASSET_BYTES = 256 * 1024

#: Bounded cache of ``(abs_path, mtime_ns) -> data_uri`` so repeated renders
#: avoid re-reading and base64-encoding static assets.
_ASSET_CACHE: Dict[Tuple[str, int], str] = {}
_MAX_CACHE_ENTRIES = 256

#: Only safe web asset MIME types may ever be inlined from staticfiles.
_ALLOWED_MIME_TYPES: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}

_CSS_URL_RE = re.compile(
    r"""url\(\s*(?P<quote>['"]?)(?P<url>[^'")\s][^')]*?)(?P=quote)\s*\)""",
    re.IGNORECASE,
)

_STYLE_LINK_RE = re.compile(
    r"""<link\b(?P<attrs>[^>]*?)/?>""",
    re.IGNORECASE,
)

_ATTR_RE = re.compile(
    r"""(?P<name>[a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')"""
)

_TAG_ASSET_ATTR_RE = re.compile(
    r"""(?P<prefix>\b(?:src|poster)\s*=\s*)(?P<quote>["'])(?P<url>[^"']+)(?P=quote)""",
    re.IGNORECASE,
)

_SRCSET_ATTR_RE = re.compile(
    r"""(?P<prefix>\bsrcset\s*=\s*)(?P<quote>["'])(?P<value>[^"']+)(?P=quote)""",
    re.IGNORECASE,
)

_INLINE_STYLE_ATTR_RE = re.compile(
    r"""(?P<prefix>\bstyle\s*=\s*)(?P<quote>["'])(?P<css>[^"']+)(?P=quote)""",
    re.IGNORECASE,
)


def _inline_style_escape(source: str) -> str:
    """Escape ``</style`` so an inlined stylesheet cannot break out of ``<style>``."""
    return re.sub(r"</(style)", r"<\\/\1", source, flags=re.IGNORECASE)


def _static_url_prefix() -> str:
    try:
        from django.conf import settings

        prefix = str(getattr(settings, "STATIC_URL", "/static/") or "/static/")
    except Exception:  # noqa: BLE001 - settings unavailable outside Django
        prefix = "/static/"
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix


def _normalize_static_relpath(raw: str) -> Optional[str]:
    """Normalize a static-relative POSIX path, rejecting any traversal or scheme."""
    if not raw or "\x00" in raw:
        return None
    # Strip query string and fragment (e.g. ?v=123#icon)
    cleaned = raw.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned:
        return None
    cleaned = unquote(cleaned)
    if "\x00" in cleaned or "\\" in cleaned:
        return None
    norm = posixpath.normpath(cleaned)
    if norm in (".", "..") or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


def _extract_static_relpath(url: str, static_url: str) -> Optional[str]:
    """Return the staticfiles-relative path if ``url`` points under ``static_url``."""
    stripped = url.strip()
    if not stripped:
        return None
    lower = stripped.lower()
    if lower.startswith(
        ("data:", "http://", "https://", "//", "blob:", "mailto:", "javascript:", "#")
    ):
        return None
    if stripped.startswith(static_url):
        return _normalize_static_relpath(stripped[len(static_url) :])
    return None


def _find_static_file(relpath: str) -> Optional[str]:
    from django.contrib.staticfiles import finders

    safe = _normalize_static_relpath(relpath)
    if not safe:
        return None
    found = finders.find(safe)
    if isinstance(found, (list, tuple)):
        found = found[0] if found else None
    if not found or not os.path.isfile(found):
        return None
    return str(found)


def asset_data_uri(
    relpath: str,
    *,
    max_bytes: int = DEFAULT_MAX_INLINE_ASSET_BYTES,
) -> Optional[str]:
    """Encode a Django static file as a ``data:`` URI, or ``None`` if disallowed/missing."""
    safe = _normalize_static_relpath(relpath)
    if not safe:
        return None
    ext = posixpath.splitext(safe)[1].lower()
    mime = _ALLOWED_MIME_TYPES.get(ext)
    if mime is None:
        return None
    abs_path = _find_static_file(safe)
    if abs_path is None:
        return None
    try:
        stat = os.stat(abs_path)
    except OSError:
        return None
    if stat.st_size > max_bytes:
        logger.debug(
            "Skipping MCP App static asset %s (%d bytes > limit %d)",
            safe,
            stat.st_size,
            max_bytes,
        )
        return None
    cache_key = (abs_path, stat.st_mtime_ns)
    cached = _ASSET_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        with open(abs_path, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError:
        return None
    if len(raw) > max_bytes:
        return None
    if mime is None:
        guessed, _ = mimetypes.guess_type(abs_path)
        mime = guessed or "application/octet-stream"
    encoded = base64.b64encode(raw).decode("ascii")
    uri = "data:%s;base64,%s" % (mime, encoded)
    if len(_ASSET_CACHE) >= _MAX_CACHE_ENTRIES:
        _ASSET_CACHE.clear()
    _ASSET_CACHE[cache_key] = uri
    return uri


def inline_css_assets(
    css: str,
    css_static_path: str = "",
    *,
    static_url: Optional[str] = None,
    max_bytes: int = DEFAULT_MAX_INLINE_ASSET_BYTES,
) -> str:
    """Rewrite relative and ``/static/`` ``url(...)`` references in CSS to data URIs."""
    if "url(" not in css and "URL(" not in css:
        return css
    prefix = static_url if static_url is not None else _static_url_prefix()
    base_dir = posixpath.dirname(_normalize_static_relpath(css_static_path) or "")

    def _replace(match: re.Match[str]) -> str:
        raw_url = match.group("url").strip()
        rel = _extract_static_relpath(raw_url, prefix)
        if rel is None:
            lower = raw_url.lower()
            if not lower.startswith(("data:", "http://", "https://", "//", "blob:", "#", "/")):
                joined = posixpath.join(base_dir, raw_url) if base_dir else raw_url
                rel = _normalize_static_relpath(joined)
        if rel is None:
            return match.group(0)
        uri = asset_data_uri(rel, max_bytes=max_bytes)
        if uri is None:
            return match.group(0)
        return 'url("%s")' % uri

    return _CSS_URL_RE.sub(_replace, css)


def _inline_stylesheet_link(
    match: re.Match[str],
    static_url: str,
    max_bytes: int,
) -> str:
    attrs_raw = match.group("attrs")
    attrs: Dict[str, str] = {}
    for am in _ATTR_RE.finditer(attrs_raw):
        val = am.group("dq") if am.group("dq") is not None else am.group("sq")
        attrs[am.group("name").lower()] = val or ""
    rel_attr = attrs.get("rel", "").lower().split()
    href = attrs.get("href", "")
    if "stylesheet" not in rel_attr or not href:
        return match.group(0)
    static_rel = _extract_static_relpath(href, static_url)
    if static_rel is None or posixpath.splitext(static_rel)[1].lower() != ".css":
        return match.group(0)
    abs_path = _find_static_file(static_rel)
    if abs_path is None:
        return match.group(0)
    try:
        if os.path.getsize(abs_path) > max_bytes:
            return match.group(0)
        with open(abs_path, encoding="utf-8") as handle:
            css = handle.read()
    except (OSError, UnicodeDecodeError):
        return match.group(0)
    inlined = inline_css_assets(css, static_rel, static_url=static_url, max_bytes=max_bytes)
    return "<style>%s</style>" % _inline_style_escape(inlined)


def _rewrite_srcset(value: str, static_url: str, max_bytes: int) -> str:
    parts = []
    changed = False
    for entry in value.split(","):
        stripped = entry.strip()
        if not stripped:
            continue
        tokens = stripped.split(None, 1)
        url = tokens[0]
        descriptor = (" " + tokens[1]) if len(tokens) > 1 else ""
        rel = _extract_static_relpath(url, static_url)
        if rel is not None:
            uri = asset_data_uri(rel, max_bytes=max_bytes)
            if uri is not None:
                parts.append(uri + descriptor)
                changed = True
                continue
        parts.append(stripped)
    return ", ".join(parts) if changed else value


def inline_html_assets(
    html: str,
    *,
    static_url: Optional[str] = None,
    max_bytes: int = DEFAULT_MAX_INLINE_ASSET_BYTES,
) -> str:
    """Inline relative ``/static/`` stylesheets, images, srcset, and CSS ``url()`` in HTML."""
    prefix = static_url if static_url is not None else _static_url_prefix()
    if prefix not in html:
        return html

    if "<link" in html or "<LINK" in html:
        html = _STYLE_LINK_RE.sub(lambda m: _inline_stylesheet_link(m, prefix, max_bytes), html)

    def _replace_attr(match: re.Match[str]) -> str:
        rel = _extract_static_relpath(match.group("url"), prefix)
        if rel is None:
            return match.group(0)
        uri = asset_data_uri(rel, max_bytes=max_bytes)
        if uri is None:
            return match.group(0)
        q = match.group("quote")
        return "%s%s%s%s" % (match.group("prefix"), q, uri, q)

    html = _TAG_ASSET_ATTR_RE.sub(_replace_attr, html)

    if "srcset" in html.lower():
        html = _SRCSET_ATTR_RE.sub(
            lambda m: (
                "%s%s%s%s"
                % (
                    m.group("prefix"),
                    m.group("quote"),
                    _rewrite_srcset(m.group("value"), prefix, max_bytes),
                    m.group("quote"),
                )
            ),
            html,
        )

    if "style=" in html.lower() and "url(" in html.lower():
        html = _INLINE_STYLE_ATTR_RE.sub(
            lambda m: (
                "%s%s%s%s"
                % (
                    m.group("prefix"),
                    m.group("quote"),
                    inline_css_assets(m.group("css"), static_url=prefix, max_bytes=max_bytes),
                    m.group("quote"),
                )
            ),
            html,
        )
    return html


def _rewrite_vnode_assets(node: Any, static_url: str, max_bytes: int) -> bool:
    """Recursively rewrite ``/static/`` attribute values in a serialized VDOM patch node."""
    if not isinstance(node, dict):
        return False
    changed = False
    attrs = node.get("attrs")
    if isinstance(attrs, dict):
        for attr_name in ("src", "poster"):
            val = attrs.get(attr_name)
            if isinstance(val, str) and static_url in val:
                rel = _extract_static_relpath(val, static_url)
                if rel is not None:
                    uri = asset_data_uri(rel, max_bytes=max_bytes)
                    if uri is not None:
                        attrs[attr_name] = uri
                        changed = True
        srcset = attrs.get("srcset")
        if isinstance(srcset, str) and static_url in srcset:
            rewritten = _rewrite_srcset(srcset, static_url, max_bytes)
            if rewritten != srcset:
                attrs["srcset"] = rewritten
                changed = True
        style_val = attrs.get("style")
        if isinstance(style_val, str) and static_url in style_val:
            rewritten = inline_css_assets(style_val, static_url=static_url, max_bytes=max_bytes)
            if rewritten != style_val:
                attrs["style"] = rewritten
                changed = True
    children = node.get("children")
    if isinstance(children, list):
        for child in children:
            if _rewrite_vnode_assets(child, static_url, max_bytes):
                changed = True
    return changed


def inline_frame_assets(
    frame_text: str,
    *,
    static_url: Optional[str] = None,
    max_bytes: int = DEFAULT_MAX_INLINE_ASSET_BYTES,
) -> str:
    """Rewrite ``/static/`` asset references inside an outgoing WebSocket JSON frame."""
    prefix = static_url if static_url is not None else _static_url_prefix()
    if prefix not in frame_text:
        return frame_text
    try:
        frame = json.loads(frame_text)
    except ValueError:
        return frame_text
    if not isinstance(frame, dict):
        return frame_text

    changed = False
    html = frame.get("html")
    if isinstance(html, str) and prefix in html:
        rewritten = inline_html_assets(html, static_url=prefix, max_bytes=max_bytes)
        if rewritten != html:
            frame["html"] = rewritten
            changed = True

    patches = frame.get("patches")
    if isinstance(patches, list):
        for patch in patches:
            if not isinstance(patch, dict):
                continue
            ptype = patch.get("type")
            if ptype == "SetAttr":
                key = str(patch.get("key", "")).lower()
                val = patch.get("value")
                if isinstance(val, str) and prefix in val:
                    if key in ("src", "poster"):
                        rel = _extract_static_relpath(val, prefix)
                        if rel is not None:
                            uri = asset_data_uri(rel, max_bytes=max_bytes)
                            if uri is not None:
                                patch["value"] = uri
                                changed = True
                    elif key == "srcset":
                        rewritten = _rewrite_srcset(val, prefix, max_bytes)
                        if rewritten != val:
                            patch["value"] = rewritten
                            changed = True
                    elif key == "style":
                        rewritten = inline_css_assets(val, static_url=prefix, max_bytes=max_bytes)
                        if rewritten != val:
                            patch["value"] = rewritten
                            changed = True
            for field in ("node", "new_node"):
                sub = patch.get(field)
                if sub is not None and _rewrite_vnode_assets(sub, prefix, max_bytes):
                    changed = True
            phtml = patch.get("html")
            if isinstance(phtml, str) and prefix in phtml:
                rewritten = inline_html_assets(phtml, static_url=prefix, max_bytes=max_bytes)
                if rewritten != phtml:
                    patch["html"] = rewritten
                    changed = True

    return json.dumps(frame) if changed else frame_text
