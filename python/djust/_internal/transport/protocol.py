"""The djust wire-protocol version (#3658, TC9 slice 3).

One integer names the shape of the frames the server and the client exchange.
The client bundle carries the same number as ``window.djust.PROTOCOL``
(``static/djust/src/00-namespace.js``); a test parses the JS source and fails
when the two differ.

**Bump rule.** A change that an older client would misread (a removed or
renamed frame, field or effect kind, or a changed meaning) bumps the integer.
An added optional field or a new effect kind does not, because the client
skips unknown kinds.

The client sends its version in every ``mount``, ``mount_batch`` and
``live_redirect_mount`` frame (``"protocol": N``), as ``&protocol=N`` on the
SSE stream GET, and as the ``X-Djust-Protocol`` header on the HTTP POST and the
SSE message POST. A missing or different value is an outdated (cached) bundle:

* WebSocket: a ``reload`` frame, then close code :data:`PROTOCOL_CLOSE_CODE`;
* SSE stream GET: the same ``reload`` frame, then the stream ends;
* HTTP POST and SSE message POST: status 409 with :func:`mismatch_envelope`.

Old clients already obey ``{"type": "reload"}`` (the hot-reload frame), so the
check needs no code in the old bundle. If a legacy WebSocket keeps returning
without a protocol after the reload breaker trips, subsequent unmarked
handshakes for this session are refused before accept (#4426).

**Reload breaker.** A service worker or a cache that keeps serving the old page
shell would make the reload loop: the reloaded page runs the same old bundle and
is refused again. So the refusals that send a ``reload`` frame (the WebSocket
mount verbs and the SSE stream GET) are counted per session for
:data:`RELOAD_BREAKER_SECONDS` in Django's default cache. The first
:data:`RELOAD_BREAKER_LIMIT` reload, so several old tabs of one browser all
reload; the next gets no ``reload`` frame: the WebSocket closes with 4409 alone
and the SSE stream ends empty. A request with no session is never counted and
always reloads (a client IP would lump together everyone behind one proxy).
POST refusals (409) are not counted. The remedy is on the client: clear the
site data, or unregister the service worker. With a ``DummyCache`` the breaker
never trips.

``settings.DJUST_ALLOW_MISSING_PROTOCOL = True`` accepts a request that names
no version (a non-browser client, or a test that builds frames by hand). A
version that is present and different is refused regardless.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger("djust._protocol")

#: The protocol this server speaks. ``1`` was the first versioned protocol (the
#: 1.x frames); ``2`` is the one ``render`` frame with ``effects`` (#3658, TC9).
PROTOCOL_VERSION: int = 2

#: Header the client sends on HTTP and SSE-message POSTs, and the server
#: returns on HTTP answers.
PROTOCOL_HEADER = "X-Djust-Protocol"

#: Query parameter the client puts on the SSE stream GET.
PROTOCOL_QUERY_PARAM = "protocol"

#: Field the client sets on the mount verbs, and the server on
#: ``connect`` / ``sse_connect`` / ``mount``.
PROTOCOL_FIELD = "protocol"

#: WebSocket close code for a protocol mismatch (4403 and 4429 are taken).
#: A new client does not reconnect after it.
PROTOCOL_CLOSE_CODE = 4409

#: The inbound WebSocket verbs that carry the client's version.
MOUNT_VERBS = frozenset({"mount", "mount_batch", "live_redirect_mount"})

#: The ``code`` of the HTTP 409 envelope.
MISMATCH_CODE = "protocol_mismatch"

#: The window of the reload-loop breaker, in seconds.
RELOAD_BREAKER_SECONDS = 30

# 1.0.0rc3 retries ten times, with at most 1+2+4+8+16+5*30 = 181 s of
# backoff. A 30 s pause would let the client open and reset the counter.
LEGACY_WS_COOLDOWN_SECONDS = 210

#: How many refusals of one session within the window still send ``reload``;
#: the next one does not (the reload-loop breaker).
RELOAD_BREAKER_LIMIT = 2


def _allow_missing() -> bool:
    try:
        from django.conf import settings

        return bool(getattr(settings, "DJUST_ALLOW_MISSING_PROTOCOL", False))
    except Exception:  # noqa: BLE001 - settings not configured: the strict default
        return False


def parse_protocol(value: Any) -> Optional[int]:
    """The client's version as an int, or ``None`` when absent or malformed.

    Accepts an int (a JSON frame field) or a decimal string (a header or query
    value). ``bool`` is not an int here.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and len(text) <= 9:
            return int(text)
    return None


def client_protocol_ok(value: Any) -> bool:
    """True when a client that sent ``value`` speaks this server's protocol.

    ``value`` is the raw field, header or query value (``None`` when the client
    sent nothing). A missing value is accepted only under
    ``DJUST_ALLOW_MISSING_PROTOCOL``; a present one must equal
    :data:`PROTOCOL_VERSION`.
    """
    if value is None or value == "":
        return _allow_missing()
    return parse_protocol(value) == PROTOCOL_VERSION


def frame_protocol_ok(frame: Mapping[str, Any]) -> bool:
    """:func:`client_protocol_ok` for an inbound mount-verb frame."""
    return client_protocol_ok(frame.get(PROTOCOL_FIELD))


def request_protocol_ok(request: Any) -> bool:
    """:func:`client_protocol_ok` for an HTTP POST's ``X-Djust-Protocol`` header."""
    headers = getattr(request, "headers", None)
    value = headers.get(PROTOCOL_HEADER) if headers is not None else None
    return client_protocol_ok(value)


def reload_frame() -> Dict[str, Any]:
    """The frame that makes an outdated client reload the page."""
    return {"type": "reload", "reason": "protocol", PROTOCOL_FIELD: PROTOCOL_VERSION}


def _refusal_key(session_key: Optional[str]) -> Optional[str]:
    """The cache key that counts the refusals of this browser's session, or ``None``.

    Keyed on the session only: a client IP is shared by every user behind one
    proxy or NAT, so it would make one user's loop stop another user's reload.
    """
    if not session_key:
        return None
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:32]
    return "djust:protocol-refusal:" + digest


def _breaker_note_failed(exc: BaseException) -> bool:
    logger.warning("Protocol reload breaker: the cache is unavailable (%s)", type(exc).__name__)
    return True


def note_refusal(session_key: Optional[str]) -> bool:
    """Count a refusal of this session; ``True`` while it may be told to reload.

    The first :data:`RELOAD_BREAKER_LIMIT` refusals of one session within
    :data:`RELOAD_BREAKER_SECONDS` reload (several old tabs of one browser all
    reload); the next one does not, because the old bundle keeps coming back
    and another reload would loop. With no session nothing is counted and
    the client always reloads.
    """
    key = _refusal_key(session_key)
    if key is None:
        return True
    try:
        from django.core.cache import cache

        cache.add(key, 0, timeout=RELOAD_BREAKER_SECONDS)
        return int(cache.incr(key)) <= RELOAD_BREAKER_LIMIT
    except Exception as exc:  # noqa: BLE001 - a broken cache must not stop the reload
        return _breaker_note_failed(exc)


async def anote_refusal(session_key: Optional[str], *, legacy_ws: bool = False) -> bool:
    """:func:`note_refusal` for an async caller."""
    key = _refusal_key(session_key)
    if key is None:
        return True
    try:
        from django.core.cache import cache

        await cache.aadd(key, 0, timeout=RELOAD_BREAKER_SECONDS)
        reload = int(await cache.aincr(key)) <= RELOAD_BREAKER_LIMIT
        if not reload and legacy_ws:
            # Only an unversioned WebSocket should trigger the handshake
            # cooldown. SSE and clients that understand 4409 share the count.
            await cache.aadd(key + ":legacy-ws", True, timeout=LEGACY_WS_COOLDOWN_SECONDS)
        return reload
    except Exception as exc:  # noqa: BLE001 - a broken cache must not stop the reload
        return _breaker_note_failed(exc)


async def legacy_ws_cooldown(scope: Mapping[str, Any]) -> bool:
    """Refuse a looping legacy handshake before open resets its retry budget (#4426).

    A current bundle advertises its version in the URL so a manual refresh
    can connect immediately. This hint never authorizes a mount.
    """
    hint = b"%s=%d" % (PROTOCOL_QUERY_PARAM.encode("ascii"), PROTOCOL_VERSION)
    if hint in scope.get("query_string", b"").split(b"&") or _allow_missing():
        return False
    key = _refusal_key(session_key_of(scope.get("session")))
    if key is None:
        return False
    try:
        from django.core.cache import cache

        return bool(await cache.aget(key + ":legacy-ws"))
    except Exception as exc:  # noqa: BLE001 - a broken cache must not block handshakes
        _breaker_note_failed(exc)
        return False


def session_key_of(session: Any) -> Optional[str]:
    """The session's key, or ``None`` (no session, or one never saved)."""
    key = getattr(session, "session_key", None)
    return key if isinstance(key, str) and key else None


def mismatch_envelope() -> Dict[str, Any]:
    """The HTTP 409 body for a POST from an outdated client."""
    return {
        "type": "error",
        "code": MISMATCH_CODE,
        "recoverable": False,
        "error": "This page is out of date. Reload to continue.",
    }


def mismatch_response() -> Any:
    """The 409 :class:`~django.http.JsonResponse` for an outdated client's POST."""
    from django.http import JsonResponse

    response = JsonResponse(mismatch_envelope(), status=409)
    response[PROTOCOL_HEADER] = str(PROTOCOL_VERSION)
    return response


__all__ = [
    "MISMATCH_CODE",
    "MOUNT_VERBS",
    "PROTOCOL_CLOSE_CODE",
    "PROTOCOL_FIELD",
    "PROTOCOL_HEADER",
    "PROTOCOL_QUERY_PARAM",
    "PROTOCOL_VERSION",
    "RELOAD_BREAKER_LIMIT",
    "RELOAD_BREAKER_SECONDS",
    "anote_refusal",
    "client_protocol_ok",
    "frame_protocol_ok",
    "mismatch_envelope",
    "mismatch_response",
    "note_refusal",
    "parse_protocol",
    "reload_frame",
    "request_protocol_ok",
    "session_key_of",
]
