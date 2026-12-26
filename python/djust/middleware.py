"""
djust framework middleware.

Currently provides:

- :class:`DjustMainOnlyMiddleware` — honors the ``X-Djust-Main-Only: 1``
  request header (sent by the service-worker "instant shell" client) by
  trimming the response body to the inner HTML of the first ``<main>``
  element. All other responses pass through unchanged.

Users register it explicitly in ``MIDDLEWARE``; it is intentionally NOT
added automatically so existing projects are unaffected.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from django.utils.cache import patch_vary_headers

logger = logging.getLogger(__name__)


# Non-greedy match of the first <main>...</main>. Attributes on the opening
# tag are preserved in group 0 but ignored here — we only extract group 1
# (the inner HTML). Case-insensitive to tolerate <MAIN>.
_MAIN_RE = re.compile(r"<main\b[^>]*>([\s\S]*?)</main>", re.IGNORECASE)


# Content-Type tokens that carry HTML shell content. Matched after the
# MIME type is extracted (charset, boundary, etc. stripped). Kept small and
# explicit — widening this is a deliberate act.
_HTML_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
    }
)


def _is_html_response(response: Any) -> bool:
    """Return True when the response Content-Type is HTML or XHTML.

    Charset and boundary suffixes are stripped before matching so
    ``text/html; charset=utf-8`` and ``application/xhtml+xml`` both qualify.
    JSON / binary / streaming responses are passed through untouched.
    """
    content_type = response.get("Content-Type", "") or ""
    mime = content_type.lower().split(";", 1)[0].strip()
    return mime in _HTML_CONTENT_TYPES


def _extract_main_inner(html: str) -> str:
    """Return the inner HTML of the first <main>…</main>, or ``""``.

    Uses a simple regex — this is a deliberate v0.5.0 limitation. Pages
    with nested ``<!-- <main> -->`` comments or CDATA sections containing
    the literal token ``</main>`` inside ``<main>`` will confuse the
    extractor; a full HTML parser is out of scope for this release.
    """
    match = _MAIN_RE.search(html)
    if match is None:
        return ""
    return match.group(1)


class DjustMainOnlyMiddleware:
    """Middleware that honors ``X-Djust-Main-Only: 1``.

    When a request carries that header and the response is HTML, the
    response body is replaced with just the inner HTML of the first
    ``<main>`` element. ``Content-Length`` is updated and the response
    gains an ``X-Djust-Main-Only-Response: 1`` marker header so clients
    can distinguish transformed responses.

    Otherwise, the response is returned unchanged.

    The middleware is ordering-safe — it only inspects the rendered
    ``response.content`` and the ``X-Djust-Main-Only`` request header,
    so it can sit anywhere in ``MIDDLEWARE`` that sees both.
    """

    def __init__(self, get_response: Callable):
        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        response = self.get_response(request)

        # The body depends on the header, so a cache must keep the two answers
        # apart: also the whole page's, or it is served for the fragment.
        if _is_html_response(response):
            patch_vary_headers(response, ["X-Djust-Main-Only"])

        # Only act on opt-in requests.
        if request.META.get("HTTP_X_DJUST_MAIN_ONLY") != "1":
            return response

        # Error pages (4xx/5xx) typically render a full-page layout — the
        # user-facing error template, not a main-area fragment. Leaving them
        # trimmed would strip context (status message, "go back" link, etc.)
        # a shell-navigation client wouldn't otherwise see.
        status = getattr(response, "status_code", 200)
        if status >= 400:
            return response

        # Only touch HTML responses; pass JSON / binary through verbatim.
        if not _is_html_response(response):
            return response

        # Streaming responses don't have .content; skip for safety.
        if getattr(response, "streaming", False):
            return response

        raw = response.content
        try:
            html = raw.decode("utf-8")
        except UnicodeDecodeError:
            logger.warning(
                "DjustMainOnlyMiddleware: could not decode response as UTF-8; "
                "passing through unchanged for %s",
                request.path,
            )
            return response

        inner = _extract_main_inner(html)
        encoded = inner.encode("utf-8")
        response.content = encoded
        response["Content-Length"] = str(len(encoded))
        response["X-Djust-Main-Only-Response"] = "1"
        return response
