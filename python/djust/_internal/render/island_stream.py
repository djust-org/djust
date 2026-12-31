"""Islands that load while their page is being sent (``@island(..., stream=True)``, #4525).

The page goes out at once with the island's placeholder in a ``<dj-lazy-slot>``.
The loads start together, each on a thread of its own, and the response stays
open for them: each island follows the page as a ``<template>`` and a script
that puts it in its slot, in the order they finish. The script needs nothing of
the client, which starts only when the whole document has arrived.

**The wait is bounded.** For the same reason the page answers no event while the
response is open. An island that has not loaded within its ``stream_timeout`` is
left with its placeholder; the connection loads it, as any lazy island.

**The connection takes over what the page shows.** The view that streamed is
gone when the socket mounts another one. What an island loaded waits in Django's
cache (:data:`KEEP_SECONDS`) under a token only this page holds, and
:func:`adopt` gives it to the new view, with the tables it read. Without it the
mount would put the placeholder back and load the island again: that is what
happens when the cache is not shared between the processes.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import logging
import os
import re
import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from django.db import connections
from django.utils.html import escape, format_html
from django.utils.safestring import SafeString

from djust._internal.state import held_rows as _held_rows
from djust._internal.exposure.diagnostics import log_failure_for
from djust.turns import _current_turn

logger = logging.getLogger(__name__)

#: How long a loaded island waits for its page's mount.
KEEP_SECONDS = 60
#: Loads that run at once in this process. One that finds no thread within its
#: ``stream_timeout`` loads over the connection.
MAX_LOADS = min(32, (os.cpu_count() or 1) * 4)

_TOKEN = re.compile(r"[A-Za-z0-9_-]{22,64}\Z")
#: The view attribute with the page's token: set by the render that streams, and
#: on a mount from the browser's frame.
TOKEN_ATTR = "_island_fills"
#: What a component or an embedded view leaves in markup. It lives on the view
#: that built it, so such an island is shown but loaded again.
_LIVE_PARTS = ("data-component-id", "dj-view", "data-djust-embedded")

_pool: Optional[Tuple[int, ThreadPoolExecutor]] = None
_pool_lock = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    """The threads of this process (a fork starts its own)."""
    global _pool
    with _pool_lock:
        if _pool is None or _pool[0] != os.getpid():
            _pool = (os.getpid(), ThreadPoolExecutor(MAX_LOADS, thread_name_prefix="djust-island"))
        return _pool[1]


def _in_transaction() -> bool:
    """Whether this thread is in a transaction, which another thread cannot see into.

    A page's response is sent after its request's transaction, so in practice
    this is a ``TestCase``: its rows exist on this thread alone.
    """
    return any(c.in_atomic_block for c in connections.all(initialized_only=True))


class Fill:
    """One island's load for the page that is being sent."""

    def __init__(self, bound: Any, waiting: SafeString) -> None:
        self.bound = bound
        self.view = bound._view
        self.slot_id = f"island-{bound.name}"
        self.timeout: float = bound.declaration.stream_timeout
        self.waiting = waiting
        self._given_up = False
        # The language and time zone the page renders in. Not its turn: that ends
        # with the page, so ``sync_turn_wrapper`` gives the load a scope of its own.
        self._context = contextvars.copy_context()
        self._context.run(_current_turn.set, None)

    def start(self) -> "Future[str]":
        return _executor().submit(self._context.run, self._on_own_thread)

    def _on_own_thread(self) -> str:
        try:
            return self.load()
        finally:
            connections.close_all()

    def load(self) -> str:
        """Load the island and return its markup; a load that raises shows ``failed``."""
        from djust.sync_turn import sync_step

        step: Callable[[], str] = sync_step(self.view, "render", self._load)
        return step()

    def _load(self) -> str:
        bound = self.bound
        try:
            bound._load(once=True)
        except Exception as exc:  # noqa: BLE001 - shown in the island, not as a page error
            if self._given_up:
                # The page is gone, and with it what the method may have needed.
                logger.debug("Island %s failed after its page was sent", bound.name)
                return ""
            from djust._internal.exposure.diagnostics import log_failure_for

            bound._failed = True
            log_failure_for(
                logger,
                (self.view,),
                exc,
                "Streaming island %s.%s failed to load: %s",
                type(self.view).__name__,
                bound.name,
                exc,
                traceback=True,
            )
        _keep(bound)
        return str(bound._plain_markup())

    def give_up(self) -> str:
        """The markup of an island the page does not wait for any longer."""
        self._given_up = True
        logger.info(
            "Island %s.%s did not load within %.2fs; the connection loads it",
            type(self.view).__name__,
            self.bound.name,
            self.timeout,
        )
        return str(self.waiting)

    def envelope(self, markup: str) -> str:
        request = getattr(self.view, "request", None)
        nonce = getattr(request, "csp_nonce", None)
        attr = f' nonce="{escape(nonce)}"' if nonce else ""
        slot = escape(self.slot_id)
        return (
            f'<template id="djl-fill-{slot}" data-target="{slot}" data-status="ok">{markup}'
            f"</template><script{attr}>(function(d,i,t,s){{"
            f"if(d&&d.lazyFill)return d.lazyFill(i);"
            f't=document.getElementById("djl-fill-"+i);'
            f"s=document.querySelector('dj-lazy-slot[data-id=\"'+i+'\"]');"
            f'if(t&&s){{s.replaceWith(t.content);t.remove()}}}})(window.djust,"{slot}")</script>'
        )

    async def __call__(self) -> bytes:
        """The thunk of the ASGI response (``arender_chunks`` runs them together)."""
        from asgiref.sync import sync_to_async

        from djust.sync_turn import sync_step

        if await sync_to_async(_in_transaction)():
            load = sync_to_async(sync_step(self.view, "render", self._load))
            return self.envelope(await load()).encode("utf-8")
        try:
            markup = await asyncio.wait_for(asyncio.wrap_future(self.start()), self.timeout)
        except asyncio.TimeoutError:
            markup = self.give_up()
        return self.envelope(markup).encode("utf-8")


def register(bound: Any, waiting: SafeString) -> SafeString:
    """Have ``bound`` follow the page being rendered; returns its slot."""
    view = bound._view
    thunks = getattr(view, "_lazy_thunks", None)
    if thunks is None:
        thunks = view._lazy_thunks = []
    fill = Fill(bound, waiting)
    if not any(slot_id == fill.slot_id for slot_id, _fn in thunks):
        thunks.append((fill.slot_id, fill))
        view.__dict__.setdefault(TOKEN_ATTR, secrets.token_urlsafe(24))
    return format_html(
        '<dj-lazy-slot data-id="{}" data-trigger="flush">{}</dj-lazy-slot>', fill.slot_id, waiting
    )


def take_fills(view: Any) -> List[Fill]:
    """The islands to send after the page, for a response with no event loop."""
    thunks = list(getattr(view, "_lazy_thunks", None) or [])
    fills = [fn for _slot, fn in thunks if isinstance(fn, Fill)]
    if fills:
        view._lazy_thunks = [entry for entry in thunks if not isinstance(entry[1], Fill)]
    return fills


def flush(fills: Iterable[Fill]) -> Iterator[str]:
    """Load ``fills`` together and yield each one's envelope as it finishes (WSGI)."""
    if _in_transaction():
        for fill in fills:
            yield fill.envelope(fill.load())
        return
    started = time.monotonic()
    pending: Dict["Future[str]", Fill] = {fill.start(): fill for fill in fills}
    try:
        while pending:
            left = started + min(fill.timeout for fill in pending.values()) - time.monotonic()
            done, _running = concurrent.futures.wait(
                pending, timeout=max(0.0, left), return_when=concurrent.futures.FIRST_COMPLETED
            )
            for future in done:
                fill = pending.pop(future)
                try:
                    markup = future.result()
                except Exception as exc:  # noqa: BLE001 - an island must not break the page
                    log_failure_for(
                        logger,
                        (fill.bound._view,),
                        exc,
                        "Streaming island %s failed",
                        fill.slot_id,
                        traceback=True,
                    )
                    markup = str(fill.waiting)
                yield fill.envelope(markup)
            now = time.monotonic()
            for future, fill in list(pending.items()):
                if now >= started + fill.timeout:
                    del pending[future]
                    future.cancel()
                    yield fill.envelope(fill.give_up())
    finally:  # the browser left: what has not started need not
        for future in pending:
            future.cancel()


# ---------------------------------------------------------------------------
# From the page to its connection
# ---------------------------------------------------------------------------


def _owner(view: Any) -> List[Any]:
    """Whose markup it is: the same class, user and session must ask for it."""
    request = getattr(view, "request", None)
    user = getattr(request, "user", None)
    session = getattr(request, "session", None)
    pk = getattr(user, "pk", None)
    return [
        # read through getattr (#2488)
        f"{getattr(type(view), '__module__', '')}.{type(view).__qualname__}",
        None if pk is None else str(pk),
        getattr(session, "session_key", None),
    ]


def _key(token: str, name: str) -> str:
    return f"djust:island:{token}:{name}"


def _keep(bound: Any) -> None:
    from django.core.cache import cache

    token = bound._view.__dict__.get(TOKEN_ATTR)
    if not token:
        return
    reads, unknown, _known, _token = _held_rows._view_reads(bound)
    markup = bound._html
    entry = {
        "owner": _owner(bound._view),
        "html": markup,
        "reads": None if unknown else sorted(reads),
        "whole": markup is not None and not any(part in markup for part in _LIVE_PARTS),
    }
    try:
        cache.set(_key(token, bound.name), entry, KEEP_SECONDS)
    except Exception as exc:  # noqa: BLE001 - the connection loads it again
        log_failure_for(
            logger,
            (bound._view,),
            exc,
            "Island %s could not be kept for its page's mount",
            bound.name,
            level="warning",
            traceback=True,
        )


def adopt(bound: Any) -> None:
    """Give a mounting view's island what its page showed, if that is still kept."""
    view = bound._view
    token = view.__dict__.get(TOKEN_ATTR)
    if bound._html is not None or not isinstance(token, str) or not _TOKEN.match(token):
        return
    from django.core.cache import cache

    key = _key(token, bound.name)
    try:
        entry = cache.get(key)
        if entry is not None:
            cache.delete(key)
    except Exception as exc:  # noqa: BLE001 - the island loads as any lazy one
        log_failure_for(
            logger,
            (view,),
            exc,
            "Island %s could not be read from the cache",
            bound.name,
            level="warning",
            traceback=True,
        )
        return
    if entry is None or entry["owner"] != _owner(view):
        return
    if entry["html"] is None:
        bound._failed = True
        return
    if not isinstance(entry["html"], SafeString):
        return  # a cache that does not pickle: what it returns is not known to be markup
    bound._html = entry["html"]
    bound._inputs = bound._current_inputs()
    reads = entry["reads"]
    _held_rows.note_reads(bound, None if reads is None else frozenset(reads), rendered=True)
    _held_rows.render_completed(bound)
    # The page rendered without the browser's time zone, which the mount knows.
    zoned = getattr(view, "client_timezone", None) and "client_timezone" in (
        bound.declaration._names(type(view))
    )
    if not entry["whole"] or zoned:
        bound.refresh()
