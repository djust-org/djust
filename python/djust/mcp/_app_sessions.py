"""What several server processes share about one open MCP App view.

An MCP App's page has no socket: each frame is a tool call, and a load balancer
may give each call to another process. The live view is held by one of them,
the *holder*. This module keeps what the others need to find or replace it:

* :class:`AppRecord`, one row of the project's session store per open view:
  whose it is, where its page is, the session its state is saved in, and the
  holder's channel. Every call reads it, so a view closed in one process is
  closed in all of them;
* :func:`ask_holder`, which hands a call to the holder over the channel layer.

Without a shared channel layer, or when the holder does not answer (its process
is gone), the process that got the call becomes the holder: it mounts the view
from its saved state, as a reconnecting socket does. From then on the old
holder's saves are refused (the holder fence of :mod:`djust._internal.state.session_merge`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from djust._internal.exposure.diagnostics import log_failure

logger = logging.getLogger(__name__)

#: The channel-layer message a call is handed over with: the consumer method
#: ``mcp_app_call`` answers it.
MESSAGE_TYPE = "mcp_app.call"
#: How long the holder has to say that it took the call.
ACCEPT_TIMEOUT_S = 2.0
#: How long it then has to answer. A call itself waits 10 s for the view.
ANSWER_TIMEOUT_S = 30.0

_FIELD = "_djust_mcp_app"


@dataclass
class Call:
    """What one bridge call asks of an open view."""

    #: Client frames to deliver.
    frames: List[str] = field(default_factory=list)
    close: bool = False
    #: What the page has: ``[epoch, count]``, the first ``count`` frames of that
    #: epoch. A holder keeps the frames it sent until the page has them.
    seen: List[int] = field(default_factory=list)
    #: Send what the page has not seen again: a reply was lost.
    resend: bool = False
    #: Milliseconds the call may stay open until there is something to say.
    wait: int = 0
    #: What the model asks for, instead of all the above: ``name`` and ``params``.
    action: Optional[Dict[str, Any]] = None


class AppRecord:
    """The shared record of one open view. Its methods use the database."""

    def __init__(self, session: Any, data: Dict[str, Any]) -> None:
        self._session = session
        self.owner: Optional[str] = data["owner"]
        #: The view and URL the page shows (``_app_navigation.Page``).
        self.page: Dict[str, Any] = data["page"]
        self.session_key: str = data["session"]
        self.holder: str = data["holder"]
        self.timezone: Optional[str] = data.get("timezone")
        #: How often the view moved. Each holder numbers its frames from zero,
        #: so a frame's place is (epoch, number).
        self.epoch: int = data.get("epoch", 0)

    @staticmethod
    def _key(app: str, connection: str) -> str:
        """The record's session key. Not the connection id itself: the page
        knows that one, and a session key must never be known to a browser."""
        from django.utils.crypto import salted_hmac

        salt = "djust.mcp.apps:" + app
        return salted_hmac(salt, connection, algorithm="sha256").hexdigest()[:40]

    @classmethod
    def create_record(cls, app: str, connection: str, data: Dict[str, Any]) -> "AppRecord":
        from ..utils import get_session_store_class

        session = get_session_store_class()()
        session[_FIELD] = data
        session._session_key = cls._key(app, connection)
        session.save(must_create=True)
        return cls(session, data)

    @classmethod
    def load_record(cls, app: str, connection: str) -> "Optional[AppRecord]":
        """The record as stored now, or None for a view that is not open."""
        from ..utils import get_session_store_class

        session = get_session_store_class()(cls._key(app, connection))
        data = session.get(_FIELD)
        return cls(session, data) if data else None

    # -- the id the model knows the view by -----------------------------------
    # Not the connection id: whoever has that one can send the view's events.

    @classmethod
    def _names(cls, app: str, view_id: str) -> Any:
        from ..utils import get_session_store_class

        return get_session_store_class()(cls._key(app + ":view-id", view_id))

    @classmethod
    def name_view(cls, app: str, view_id: str, connection: str, owner: Optional[str]) -> None:
        """Let ``view_id`` mean this view: the page that shows it opened it anew."""
        names = cls._names(app, view_id)
        data = names.get(_FIELD)
        if data and data["owner"] != owner:
            return
        names[_FIELD] = {"connection": connection, "owner": owner}
        names._session_key = cls._key(app + ":view-id", view_id)
        names.save(must_create=not data)

    @classmethod
    def view_named(cls, app: str, view_id: str, owner: Optional[str]) -> Optional[str]:
        """The connection id of ``owner``'s view, or None."""
        data = cls._names(app, view_id).get(_FIELD)
        return str(data["connection"]) if data and data["owner"] == owner else None

    @classmethod
    def unname(cls, app: str, view_id: str, connection: str) -> None:
        names = cls._names(app, view_id)
        if (names.get(_FIELD) or {}).get("connection") == connection:
            names.delete()

    def update_record(self, **fields: Any) -> bool:
        """Store ``fields``; False when the view was closed meanwhile."""
        from django.contrib.sessions.backends.base import UpdateError

        self._session[_FIELD] = {**self._session[_FIELD], **fields}
        try:
            self._session.save()
        except UpdateError:
            return False
        for name, value in fields.items():
            setattr(self, name, value)
        return True

    def delete(self) -> None:
        self._session.delete()


def _shared_layer() -> Any:
    """The channel layer, when it reaches other processes; else None."""
    from channels.layers import InMemoryChannelLayer, get_channel_layer

    layer = get_channel_layer()
    return None if isinstance(layer, InMemoryChannelLayer) else layer


async def ask_holder(holder: str, connection: str, call: Call) -> Optional[Dict[str, Any]]:
    """The holder's reply to this call, or None when it did not take the call.

    Raises ``RuntimeError`` when it took the call and never answered: the call
    may have run, so it must not be run again.
    """
    layer = _shared_layer()
    if layer is None or not holder:
        return None
    token = secrets.token_urlsafe(8)
    try:
        answers = await layer.new_channel()
        await layer.send(
            holder,
            {
                "type": MESSAGE_TYPE,
                "connection": connection,
                "call": asdict(call),
                "answer_to": answers,
                "token": token,
            },
        )
        accepted = await _receive(layer, answers, token, ACCEPT_TIMEOUT_S)
    except asyncio.TimeoutError:
        return None
    except Exception as exc:  # noqa: BLE001 - a layer that fails is a holder out of reach
        log_failure(logger, exc, "MCP App call could not be handed over", traceback=False)
        return None
    if "reply" not in accepted:
        try:
            accepted = await _receive(layer, answers, token, ANSWER_TIMEOUT_S + call.wait / 1000)
        except asyncio.TimeoutError:
            raise RuntimeError("the process holding the view did not answer") from None
    reply = json.loads(accepted["reply"])
    if reply is None:
        raise RuntimeError("the process holding the view failed")
    return dict(reply)


async def _receive(layer: Any, channel: str, token: str, timeout: float) -> Dict[str, Any]:
    async def matching() -> Dict[str, Any]:
        while True:
            message = await layer.receive(channel)
            if message.get("token") == token:
                return dict(message)

    return await asyncio.wait_for(matching(), timeout)


async def answer(message: Dict[str, Any], **fields: Any) -> None:
    """Tell the process that handed a call over in ``message`` that it was taken (no
    fields), or its ``reply``."""
    layer = _shared_layer()
    if layer is not None:
        await layer.send(
            message["answer_to"], {"type": "mcp_app.answer", "token": message["token"], **fields}
        )
