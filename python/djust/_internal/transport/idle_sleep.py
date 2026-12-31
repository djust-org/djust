"""An open page that nothing happens on holds little memory.

Most of what an open page holds is the renderer's: the tree of the page the
browser shows, against which the next render is diffed, and the caches that make
that render fast. For a page nobody touches for a while, ``RustLiveView.sleep``
packs the tree and drops the caches. The view itself stays as it is, with its
attributes, timers, subscriptions and presence, so nothing in an application can
tell. The next render unpacks the tree and renders the whole template once.

Nothing here runs on a turn. The two loops that wake up for an open connection
anyway, the client's ping (WebSocket) and the keepalive (SSE), ask each view how
long its page has been the same.
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional

from djust._internal.exposure.diagnostics import log_failure_for

logger = logging.getLogger(__name__)

SETTING = "sleep_idle_pages_after"
#: A page that packs to less than this (a table of about 100 rows in the
#: compact binary arena format, #4527) stays as it is.
_MIN_BYTES = 4 * 1024


def _after() -> Optional[float]:
    """Seconds without a render until a page sleeps, or ``None`` for never."""
    from djust.config import config

    value = config.get(SETTING, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _due(view: Any, after: float) -> List[Any]:
    """The renderers of ``view``'s page that have been idle for ``after`` seconds."""
    from djust._internal.state.held_rows import _tree

    due = []
    for node in _tree(view):
        rust_view = getattr(node, "_rust_view", None)
        idle_seconds = getattr(rust_view, "idle_seconds", None)
        if idle_seconds is None:
            continue
        idle = idle_seconds()
        if idle is not None and idle >= after:
            due.append(rust_view)
    return due


def _sleep(renderers: List[Any]) -> None:
    for rust_view in renderers:
        rust_view.sleep(_MIN_BYTES)


async def sleep_if_idle(view: Any, render_lock: Any) -> None:
    """Pack ``view``'s page if it has been idle long enough and no turn is running."""
    after = _after()
    if after is None or view is None or render_lock is None or render_lock.locked():
        return
    async with render_lock:
        try:
            due = _due(view, after)
            if due:
                from asgiref.sync import sync_to_async

                await sync_to_async(_sleep)(due)
        except Exception as exc:  # noqa: BLE001 - only memory is at stake
            log_failure_for(logger, (view,), exc, "Could not put an idle page to sleep")
