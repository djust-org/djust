"""
Server-push API for djust LiveView.

Allows background tasks (Celery, management commands, cron jobs) to push
state updates to connected LiveView clients.
"""

import contextlib
import contextvars
import hashlib
import json
import logging
import re
import sys
import uuid
from typing import Any, FrozenSet, Iterator, Optional, Union

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

logger = logging.getLogger(__name__)

#: The most scopes one session may be in: every scope is a channel-layer group
#: membership (a join per scope, and a key per scope with the Redis layer).
MAX_PUSH_SCOPES = 64

#: What ``scope=`` and a view's ``push_scope`` accept: a string or an int (a
#: room slug, a document id), or, for ``push_scope`` only, several of them.
PushScope = Union[str, int]

_VIEW_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")

# Set by ``LiveViewConsumer.handle_event`` to the originating session's channel
# name while a user event is being handled (and reset afterward). When a handler
# calls ``push_to_view`` for its OWN view, the broadcast is tagged with this
# origin so the originating session can skip its own self-broadcast (#1677):
# that session's direct event response already reflects the state, and
# re-applying the redundant self-broadcast churns the single client-side VDOM
# version counter — under rapid event bursts that reads as non-sequential
# versions → a full-HTML ``request_html`` recovery storm + intermittent WS
# reconnect. The ContextVar is ``None`` outside event handling (Celery,
# management commands, cron, cross-view pushes), so those broadcasts are never
# suppressed. Worst case if the context doesn't propagate: the tag is ``None``
# and nothing is suppressed (no regression).
origin_channel: "contextvars.ContextVar[str | None]" = contextvars.ContextVar(
    "djust_push_origin_channel", default=None
)


class _OriginTurn:
    """The handler turn that set ``origin_channel``; closed when it ends."""

    __slots__ = ("channel", "open")

    def __init__(self, channel: Optional[str]) -> None:
        self.channel = channel
        self.open = True


# An asyncio task copies the context it was created in, so a task started
# during a turn (a pump a service launched, ``start_async`` work) would keep
# ``origin_channel`` after the turn ends, and its later pushes would be skipped
# on the socket that started it although they are news there. The turn is a
# shared object the copy also holds: closing it at the end of the turn retires
# the tag in every copy at once.
_origin_turn: "contextvars.ContextVar[_OriginTurn | None]" = contextvars.ContextVar(
    "djust_push_origin_turn", default=None
)


@contextlib.contextmanager
def originating_turn(channel: Optional[str]) -> Iterator[None]:
    """Tag the pushes sent while the block runs with ``channel`` (#1677).

    The tag ends with the block, also for tasks started inside it.
    """
    turn = _OriginTurn(channel)
    channel_token = origin_channel.set(channel)
    turn_token = _origin_turn.set(turn)
    try:
        yield
    finally:
        turn.open = False
        _origin_turn.reset(turn_token)
        origin_channel.reset(channel_token)


def current_origin_channel() -> Optional[str]:
    """The originator tag for a push sent now, or ``None``.

    ``origin_channel`` as set, except a value that a handler turn set and that
    outlived the turn (it was copied into a task the turn started).
    """
    channel = origin_channel.get()
    if channel is None:
        return None
    turn = _origin_turn.get()
    if turn is not None and not turn.open and turn.channel == channel:
        return None
    return channel


def view_group_name(view_path: str) -> str:
    """Return the channel-layer group name for a view path."""
    return f"djust_view_{view_path.replace('.', '_')}"


def _scope_key(scope: Any) -> str:
    """Validate one scope value and return its canonical string."""
    if isinstance(scope, bool) or not isinstance(scope, (str, int)):
        raise TypeError(
            f"A push scope must be a str or an int, got {type(scope).__name__}: {scope!r}"
        )
    key = str(scope)
    if not key:
        raise ValueError("A push scope must not be empty")
    return key


def push_scope_group_name(view_path: str, scope: PushScope, tenant_scope: str = "") -> str:
    """Return the channel-layer group for ONE scope of a view (#3004).

    Sessions of ``view_path`` whose view sets ``push_scope`` to ``scope`` are
    in this group, and ``push_to_view(view_path, scope=scope)`` sends to it.
    The name is a digest of the view path and the scope, so any scope string
    maps to a valid group name (Channels allows only ``[A-Za-z0-9_.-]``, under
    100 characters) and two different scopes never share a group.

    ``tenant_scope`` (``"tenant:<id>"``, see ``djust._internal.state.tenant_state``) puts the
    group in that tenant's namespace: two tenants that use the same scope
    string (a room named ``general``, a document id ``7``) do not share a
    group. ``""`` (a view that is not tenant-scoped) keeps the unqualified
    name. The tenant-qualified name is a different family (``djust_tscope_``),
    hashed over a JSON array, so no scope string, whatever it contains, can
    spell another tenant's name.
    """
    key = _scope_key(scope)
    if tenant_scope:
        basis = json.dumps([view_path, tenant_scope, key])
        return f"djust_tscope_{hashlib.sha256(basis.encode()).hexdigest()[:40]}"
    digest = hashlib.sha256(f"{view_path}\x00{key}".encode()).hexdigest()[:40]
    return f"djust_scope_{digest}"


def _is_tenant_scoped(obj: Any) -> bool:
    """Whether a view (or view class) is tenant-scoped: it has the
    ``get_state_key_prefix`` hook ``TenantMixin`` provides, the test the saved
    state and the snapshot token use (:mod:`djust._internal.state.tenant_state`)."""
    return callable(getattr(obj, "get_state_key_prefix", None))


def view_tenant_scope(view: Any) -> Optional[str]:
    """The tenant namespace of ``view``'s scoped-push groups.

    ``""`` for a view that is not tenant-scoped, ``"tenant:<id>"`` for a
    tenant view with a resolved tenant, ``None`` for a tenant view with none:
    it joins no scoped group, as it reads and writes no saved state.

    The namespace is derived from the tenant's id, the one derivation the
    publishing side (``push_to_view(tenant=...)``) also uses, not from
    ``get_state_key_prefix()``: an override of that hook changes the scope of
    saved state and must not move the view out of the groups a publisher
    names. Reading an attribute also keeps application code off the event
    loop, where this runs after every turn.
    """
    if not _is_tenant_scoped(view):
        return ""
    tenant_id = getattr(getattr(view, "_tenant", None), "id", None)
    if tenant_id is None:
        return None
    from djust._internal.state.tenant_state import tenant_scope_for_id

    return tenant_scope_for_id(tenant_id)


class _AmbientTenant:
    """Default of ``push_to_view(tenant=...)``: the tenant bound to this context."""

    def __repr__(self) -> str:
        return "AMBIENT_TENANT"


AMBIENT_TENANT: Any = _AmbientTenant()


def _target_is_tenant_scoped(view_path: str) -> Optional[bool]:
    """Whether the view class at ``view_path`` is tenant-scoped, or ``None``
    when this process has not imported it (a Celery worker, a management
    command). Never imports anything."""
    module, _, name = view_path.rpartition(".")
    loaded = sys.modules.get(module)
    cls = getattr(loaded, name, None) if loaded is not None else None
    return _is_tenant_scoped(cls) if isinstance(cls, type) else None


#: View paths already warned about by :func:`_publish_tenant_scope`.
_WARNED_NO_TENANT: set = set()


def _publish_tenant_scope(view_path: str, tenant: Any, warn: bool = True) -> str:
    """The tenant namespace a scoped push to ``view_path`` is published into.

    Only a tenant-scoped view has tenant namespaces: a push to a view that is
    known not to be one (``TenantMixin`` is not in its bases) is unqualified
    whichever tenant is bound, so a tenant's handler, or an HTTP view under
    ``TenantMiddleware``, still reaches the plain view's sessions. For a
    tenant-scoped view, or one this process has not imported:

    ``tenant`` is a tenant id, a ``TenantInfo`` (anything with an ``id``),
    ``None`` for "no tenant", or ``AMBIENT_TENANT`` (the default) for the
    tenant bound to the running context: a tenant view's event handler and
    push or NOTIFY turn run with their own tenant bound, so a push they
    publish stays in that tenant without saying so. A context with no tenant
    (a Celery task, a management command) publishes to the unqualified
    groups, which no tenant-scoped session joins; a task that serves a tenant
    passes ``tenant=``. That case is logged once per view path.
    """
    known = _target_is_tenant_scoped(view_path)
    if known is False:
        return ""
    ambient = tenant is AMBIENT_TENANT
    if ambient:
        tenant = None
        # Only if the tenants package is in use: a project without tenants
        # never pays for importing it.
        if "djust.tenants.middleware" in sys.modules:
            from djust.tenants.middleware import get_current_tenant

            tenant = get_current_tenant()
    if tenant is None:
        # Only a push that named no tenant and found none bound is logged: an
        # explicit ``tenant=None`` is the caller saying there is none.
        if warn and ambient and known is not False and view_path not in _WARNED_NO_TENANT:
            _WARNED_NO_TENANT.add(view_path)
            if known:
                logger.warning(
                    "A scoped push to %s has no tenant, so no session of that tenant-scoped "
                    "view receives it; pass tenant= (a tenant id) from code that runs "
                    "outside a tenant's request",
                    view_path,
                )
            else:
                logger.warning(
                    "A scoped push to %s has no tenant, and this process has not imported "
                    "the view: if it is tenant-scoped no session receives the push, pass "
                    "tenant= (a tenant id); if it is not, pass tenant=None",
                    view_path,
                )
        return ""
    from djust._internal.state.tenant_state import tenant_scope_for_id

    return tenant_scope_for_id(getattr(tenant, "id", tenant))


def presence_scope_group_name(view_path: str, presence_key: str) -> str:
    """Return the channel-layer group of the sessions of ``view_path`` that
    share one presence key (#3095).

    ``PresenceMixin`` puts every WebSocket session of a presence view in the
    group of its presence key, and sends a scoped presence-change broadcast
    there, so a join or leave wakes only the sessions that count the same
    presence. A separate namespace from :func:`push_scope_group_name`, so no
    ``push_scope`` value can collide with it.
    """
    digest = hashlib.sha256(f"{view_path}\x00presence\x00{presence_key}".encode()).hexdigest()[:40]
    return f"djust_pscope_{digest}"


def view_push_scopes(view: Any) -> FrozenSet[str]:
    """The scope keys a view instance asks to receive scoped pushes for.

    Reads ``view.push_scope``: ``None`` (the default) means none; a str or an
    int is one scope; a list, tuple or set is several (at most
    ``MAX_PUSH_SCOPES``). An invalid value raises ``TypeError`` /
    ``ValueError``.
    """
    raw = getattr(view, "push_scope", None)
    if raw is None:
        return frozenset()
    if isinstance(raw, (str, int)):
        return frozenset((_scope_key(raw),))
    # A list, tuple or set -- NOT any iterable: a generator or ``map`` would
    # be used up by the first sync, and the next one would leave every group.
    if isinstance(raw, (list, tuple, set, frozenset)):
        if len(raw) > MAX_PUSH_SCOPES:
            raise ValueError(
                f"push_scope has {len(raw)} scopes; at most {MAX_PUSH_SCOPES} are allowed"
            )
        return frozenset(_scope_key(item) for item in raw)
    raise TypeError(
        "push_scope must be None, a str, an int, or a list, tuple or set of them; "
        f"got {type(raw).__name__}"
    )


#: Where ``consumer._push_scope_groups`` records the live-task group. No scope
#: an application would write contains a NUL.
_LIVE_TASK_SCOPE = "\x00djust.live_tasks"


async def _live_task_group(view: Any) -> Optional[str]:
    """The group that tells ``view`` its background tasks changed, or ``None``
    for a view without :class:`djust.live_tasks.LiveTaskMixin`."""
    if getattr(type(view), "_djust_live_tasks", False) is not True:
        return None
    if "_live_task_scope_id" in vars(view):
        # Settled by an earlier turn: a name to format, no thread hop.
        settled: Optional[str] = view._live_task_group()
        return settled
    from asgiref.sync import sync_to_async

    from .sync_turn import sync_step

    try:
        # On the session's thread: it reads the user, which may be lazy.
        group: Optional[str] = await sync_to_async(sync_step(view, "hook", view._live_task_group))()
        return group
    except Exception as exc:  # noqa: BLE001 - the page works without live progress
        from djust._internal.exposure.diagnostics import log_failure_for

        log_failure_for(
            logger,
            (view,),
            exc,
            "%s gets no live task updates: %s",
            type(view).__name__,
            exc,
            level="warning",
        )
        return None


async def _child_live_task_groups(view: Any) -> list[tuple[str, Any, str]]:
    """``(child_id, child, group)`` for embedded/sticky children mixing in ``LiveTaskMixin``."""
    getter = getattr(view, "_get_all_child_views", None)
    if not callable(getter):
        return []
    children = getter() or {}
    if not isinstance(children, dict):
        return []
    found: list[tuple[str, Any, str]] = []
    for child_id, child in list(children.items()):
        group = await _live_task_group(child)
        if group:
            found.append((child_id, child, group))
    return found


async def sync_push_scope_groups(consumer: Any, view: Any) -> None:
    """Make ``consumer``'s scoped-push group membership match ``view.push_scope``.

    Joins the group of every scope the view now has and leaves the groups of
    scopes it dropped, so a view can move between scopes (a player changing
    rooms) by assigning ``self.push_scope``. Idempotent; called by the
    WebSocket transport after mount and after every event, server-push, tick
    and ``handle_info`` turn, while the turn still holds the render lock. An
    invalid ``push_scope`` is logged (once, until it is valid again) and
    treated as "no scopes"; a failed join or leave is logged and retried on
    the next call.
    """
    from djust._internal.state import live_queries as _live_queries

    _live_queries.sync(consumer, view)
    view_path = getattr(consumer, "_view_path", None) or ""
    joined: dict = getattr(consumer, "_push_scope_groups", None) or {}
    tenant_scope = ""
    try:
        wanted = view_push_scopes(view) if view is not None and view_path else frozenset()
        if wanted:
            try:
                scope_of = view_tenant_scope(view)
            except Exception:  # noqa: BLE001 - app hook; fail closed, as for no tenant
                scope_of = None
            if scope_of is None:
                # A tenant view with no resolved tenant has no tenant
                # namespace to join: it receives no scoped pushes. Once per
                # consumer until it resolves: this runs after every turn.
                if not getattr(consumer, "_push_scope_tenantless_logged", False):
                    logger.warning(
                        "%s has a push_scope but no resolved tenant; it receives no scoped pushes",
                        type(view).__name__,
                    )
                    consumer._push_scope_tenantless_logged = True
                wanted = frozenset()
            else:
                consumer._push_scope_tenantless_logged = False
                tenant_scope = scope_of
    except (TypeError, ValueError):
        # Once per consumer until the value becomes valid again: this runs
        # after every tick, and a tick can be every few milliseconds.
        if not getattr(consumer, "_push_scope_invalid_logged", False):
            logger.warning(
                "%s.push_scope is invalid (a str, an int, a list, tuple or set of at "
                "most %d of them, or None); it receives no scoped pushes",
                type(view).__name__,
                MAX_PUSH_SCOPES,
            )
            consumer._push_scope_invalid_logged = True
        wanted = frozenset()
    else:
        consumer._push_scope_invalid_logged = False
    channel_layer = getattr(consumer, "channel_layer", None)
    if channel_layer is not None:
        await _sync_presence_scope_group(consumer, view, view_path, channel_layer)
    task_group = await _live_task_group(view) if channel_layer is not None else None
    child_task_groups = (
        await _child_live_task_groups(view)
        if channel_layer is not None and view is not None
        else []
    )
    if channel_layer is None or (
        not wanted and not joined and not task_group and not child_task_groups
    ):
        return
    current = dict(joined)
    wanted_groups = {key: push_scope_group_name(view_path, key, tenant_scope) for key in wanted}
    if task_group:
        wanted_groups[_LIVE_TASK_SCOPE] = task_group
    for child_id, _child, child_group in child_task_groups:
        wanted_groups[f"{_LIVE_TASK_SCOPE}:{child_id}"] = child_group
    # A group another view of the socket still names stays joined: the channel
    # is one member of it for every view (#3252). A scope whose group name
    # changed (the view's tenant did) is left and joined again below.
    kept = _groups_of_other_views(consumer)
    for key in sorted(k for k in current if wanted_groups.get(k) != current[k]):
        try:
            if current[key] not in kept:
                await channel_layer.group_discard(current[key], consumer.channel_name)
        except Exception:  # noqa: BLE001 - kept, so the next sync retries the leave
            logger.warning("Error leaving a scoped push group of %s", view_path)
            continue
        del current[key]
    for key in sorted(set(wanted_groups) - set(current)):
        group = wanted_groups[key]
        try:
            await channel_layer.group_add(group, consumer.channel_name)
        except Exception:  # noqa: BLE001 - retried on the next turn
            logger.warning("Error joining a scoped push group of %s", view_path)
            continue
        current[key] = group
    consumer._push_scope_groups = current
    refreshed_groups: set[str] = set()
    if task_group and joined.get(_LIVE_TASK_SCOPE) != task_group and view._has_active_live_tasks():
        refreshed_groups.add(task_group)
    for child_id, child, child_group in child_task_groups:
        scope_key = f"{_LIVE_TASK_SCOPE}:{child_id}"
        if joined.get(scope_key) != child_group and child._has_active_live_tasks():
            refreshed_groups.add(child_group)
    for group in sorted(refreshed_groups):
        # The page was rendered before this join: a task that finished in
        # between was announced to nobody here, so look once more.
        try:
            await channel_layer.send(consumer.channel_name, live_tasks_changed_message(group))
        except Exception:  # noqa: BLE001 - the next change is announced as usual
            logger.warning("Error refreshing the live tasks of %s", view_path)


def _groups_of_other_views(consumer: Any) -> set:
    from .runtime import _groups_of_other_views as groups

    return groups(consumer)


def _presence_probe(view: Any, need_key: bool, need_count: bool) -> tuple:
    """Runs on the session's thread: the view's presence key (application code
    that may touch the database) and whether its ``online_count`` is stale."""
    from .sync_turn import run_sync_step

    return run_sync_step(view, "hook", _probe_presence, view, need_key, need_count)


def _probe_presence(view: Any, need_key: bool, need_count: bool) -> tuple:
    key = view.get_presence_key() if need_key else None
    stale = False
    if need_count:
        try:
            stale = len(view.list_presences()) != view.online_count
        except Exception:  # noqa: BLE001 - a backend error must not break the turn
            stale = False
    return key, stale


async def _sync_presence_scope_group(
    consumer: Any, view: Any, view_path: str, channel_layer: Any
) -> None:
    """Keep ``consumer`` in the presence-scope group of its view's presence key.

    Every WebSocket session of a ``PresenceMixin`` view whose broadcast is
    scoped (``push_scope`` set, or ``presence_broadcast_scoped = True``)
    joins, whether or not it tracks its own presence (a read-only viewer still
    shows ``online_count``). Other presence views join nothing, so a view that
    does not opt in pays nothing. While the view tracks, the key is the one ``track_presence``
    recorded (``view._presence_scope_key``). Otherwise it is computed on the
    session's own thread, once per view and ``push_scope`` value, so a viewer
    that moves rooms follows. A failed join is logged and retried on the next
    turn.

    When the join is new and the view broadcasts scoped, a peer may have joined
    or left between mount and this join (the view-wide group is joined before
    mount; this one only now). If ``online_count`` no longer matches the
    backend, the session sends itself one ``_on_presence_change``.
    """
    from .presence import PresenceMixin

    current = getattr(consumer, "_presence_scope_group", None)
    wanted: Optional[str] = None
    key: Any = None
    if (
        view is not None
        and view_path
        and isinstance(view, PresenceMixin)
        and view._presence_broadcast_is_scoped()
    ):
        if getattr(view, "_presence_tracked", False):
            key = getattr(view, "_presence_scope_key", None)
        if key is None:
            try:
                basis: Any = view_push_scopes(view)
            except (TypeError, ValueError):
                basis = None
            auto = getattr(consumer, "_presence_scope_auto", None)
            if auto is not None and auto[0] == id(view) and auto[1] == basis:
                key = auto[2]
            else:
                from asgiref.sync import sync_to_async

                try:
                    key, _ = await sync_to_async(_presence_probe)(view, True, False)
                except Exception:  # noqa: BLE001 - app code; the view-wide broadcast still works
                    key = None
                if not isinstance(key, str):
                    # Once per view and push_scope value on this connection:
                    # this runs after every turn.
                    logger.warning(
                        "%s.get_presence_key() failed or returned a non-string; the "
                        "session gets no scoped presence broadcasts",
                        type(view).__name__,
                    )
                    key = None
                consumer._presence_scope_auto = (id(view), basis, key)
        if isinstance(key, str):
            wanted = presence_scope_group_name(view_path, key)
    if wanted == current:
        return
    if current:
        try:
            if current not in _groups_of_other_views(consumer):
                await channel_layer.group_discard(current, consumer.channel_name)
        except Exception:  # noqa: BLE001 - kept, so the next sync retries the leave
            logger.warning("Error leaving the presence-scope group of %s", view_path)
            return
        consumer._presence_scope_group = None
    if not wanted:
        return
    try:
        await channel_layer.group_add(wanted, consumer.channel_name)
    except Exception:  # noqa: BLE001 - retried on the next turn
        logger.warning("Error joining the presence-scope group of %s", view_path)
        return
    consumer._presence_scope_group = wanted
    if hasattr(view, "online_count"):
        from asgiref.sync import sync_to_async

        _, stale = await sync_to_async(_presence_probe)(view, False, True)
        if stale:
            # sender_channel None: never skipped as this session's own push.
            await channel_layer.send(
                consumer.channel_name,
                {
                    "type": "server_push",
                    "state": None,
                    "handler": "_on_presence_change",
                    "payload": {},
                    "group": wanted,
                    "sender_channel": None,
                },
            )


async def leave_push_scope_groups(consumer: Any) -> None:
    """Leave every scoped-push group ``consumer`` joined (disconnect, redirect),
    and its presence-scope group (#3095). Its live queries stop too."""
    from djust._internal.state import live_queries as _live_queries

    _live_queries.leave(consumer)
    joined: dict = getattr(consumer, "_push_scope_groups", None) or {}
    consumer._push_scope_groups = {}
    presence_group = getattr(consumer, "_presence_scope_group", None)
    consumer._presence_scope_group = None
    channel_layer = getattr(consumer, "channel_layer", None)
    if channel_layer is None:
        return
    if isinstance(presence_group, str) and presence_group:
        try:
            await channel_layer.group_discard(presence_group, consumer.channel_name)
        except Exception:  # noqa: BLE001 - leaving is best effort
            logger.warning("Error leaving presence-scope group %s", presence_group)
    for group in joined.values():
        try:
            await channel_layer.group_discard(group, consumer.channel_name)
        except Exception:  # noqa: BLE001 - leaving is best effort
            logger.warning("Error leaving scoped push group %s", group)


def _push_group(
    view_path: str, scope: Optional[PushScope], tenant: Any = AMBIENT_TENANT
) -> tuple[str, str]:
    """The group a push goes to and the tenant scope it is stamped with."""
    if not _VIEW_PATH_RE.match(view_path):
        raise ValueError(
            f"Invalid view_path: {view_path!r}. Expected dotted Python path like 'myapp.views.MyView'"
        )
    if scope is None:
        # The view-wide group has no tenant in its name; the stamp lets a
        # tenant view tell the push is for another tenant. A tenant-less
        # publisher is a broadcast, not a mistake: nothing to warn about.
        return view_group_name(view_path), _publish_tenant_scope(view_path, tenant, warn=False)
    tenant_scope = _publish_tenant_scope(view_path, tenant)
    return push_scope_group_name(view_path, scope, tenant_scope), tenant_scope


def _server_push_message(
    state: Optional[dict[str, Any]],
    handler: Optional[str],
    payload: Optional[dict[str, Any]],
    group: Optional[str] = None,
    tenant_scope: str = "",
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "type": "server_push",
        "state": state,
        "handler": handler,
        "payload": payload,
        # The group this push was sent to. A socket that hosts several views
        # delivers the push to the views that joined it (#3252).
        "group": group,
        # Originating session's channel (#1677), if pushed from within an event
        # handler — lets that session skip its redundant self-broadcast.
        "sender_channel": current_origin_channel(),
        # One push, whoever receives it: viewers of a ``shared_render`` view who
        # got the same push may show the same render.
        "share_id": uuid.uuid4().hex,
    }
    # The tenant this push is for (``"tenant:<id>"``). A tenant view applies
    # only a push stamped for its own tenant or not stamped (a broadcast, or a
    # message from an older process); the key is left out when there is none,
    # so a message for no tenant is the message it always was.
    if tenant_scope:
        message["tenant_scope"] = tenant_scope
    return message


def live_tasks_changed_message(group: str) -> dict[str, Any]:
    """The push that makes a page read its background tasks again
    (:mod:`djust.live_tasks`). It carries no data, so a burst of them waiting
    for a busy page coalesces into one."""
    message = _server_push_message(None, "_on_live_tasks_changed", {}, group)
    message["sender_channel"] = None  # never skipped as the page's own echo
    return message


def push_tenant_matches(view: Any, event: dict) -> bool:
    """Whether ``view`` may apply the server push in ``event``.

    The receiving half of the tenant scoping: whichever group the message
    arrived through (the view-wide group and a database NOTIFY carry no tenant
    in their name, and a group name can be wrong), a tenant view applies only
    a push stamped for its own tenant, or for no tenant (a broadcast; also
    every message from a process that predates the stamp). A view that is not
    tenant-scoped applies any, as it always did. A tenant view with no
    resolved tenant applies only the unstamped.
    """
    stamp = event.get("tenant_scope")
    if not stamp:
        return True
    mine = view_tenant_scope(view)
    return mine == "" or mine == stamp


def push_to_presence_scope(
    view_path: str,
    presence_key: str,
    *,
    handler: Optional[str] = None,
    payload: Optional[dict[str, Any]] = None,
) -> None:
    """Push to the sessions of ``view_path`` that share ``presence_key`` (#3095).

    What ``PresenceMixin`` uses for a scoped presence-change broadcast; see
    :func:`presence_scope_group_name`. Works from sync code only, like
    :func:`push_to_view`.
    """
    if not _VIEW_PATH_RE.match(view_path):
        raise ValueError(
            f"Invalid view_path: {view_path!r}. Expected dotted Python path like 'myapp.views.MyView'"
        )
    group = presence_scope_group_name(view_path, presence_key)
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        group, _server_push_message(None, handler, payload, group)
    )


def push_to_view(
    view_path: str,
    *,
    state: Optional[dict[str, Any]] = None,
    handler: Optional[str] = None,
    payload: Optional[dict[str, Any]] = None,
    scope: Optional[PushScope] = None,
    tenant: Any = AMBIENT_TENANT,
) -> None:
    """
    Push an update to all clients connected to a LiveView.

    Works from any synchronous context: Celery tasks, management commands,
    Django signals, cron jobs, etc.

    Args:
        view_path: Dotted path to the view class (e.g. "myapp.views.DashboardView")
        state: Dict of attribute names → values to set on the view instance
        handler: Name of a handler method to call on the view instance
        payload: Dict passed as kwargs to the handler method
        scope: Reach only the sessions whose view set ``push_scope`` to this
            value (a room, a document id), instead of every session of the
            view (#3004). ``None`` (the default) reaches every session.
        tenant: With ``scope``, the tenant whose sessions it reaches: a tenant
            id or a ``TenantInfo``. A scope belongs to one tenant, so two
            tenants that use the same room name do not share it. The default
            is the tenant bound to the running context (an event handler of a
            ``TenantMixin`` view has its own); pass ``tenant=`` from a task
            that has none (Celery, a management command). ``None`` means no
            tenant: only views that are not tenant-scoped receive it. It only
            matters for a view that uses ``TenantMixin``: a push to a view
            class that is not tenant-scoped is unqualified whatever tenant is
            bound (when the class is imported in the publishing process; from
            one that has not imported it, pass ``tenant=None``). Without
            ``scope`` it does not choose a group (the view-wide group has no
            tenant in its name) but stamps the push: a tenant view applies
            only a push stamped for its own tenant or not stamped, so
            ``tenant=None`` (or a task with none) broadcasts to every tenant.

    Raises:
        ValueError: If view_path is not a valid dotted Python path, or scope
            is an empty string.
        TypeError: If scope is not a str or an int.

    Example::

        from djust import push_to_view

        # From a Celery task
        @shared_task
        def refresh_dashboard(new_count):
            push_to_view("myapp.views.DashboardView", state={"count": new_count})

        # Call a handler
        push_to_view("myapp.views.ChatView", handler="on_new_message",
                      payload={"text": "hello"})

        # Only the sessions in one room (their view set push_scope = room)
        push_to_view("games.views.RoomView", handler="handle_refresh",
                     scope="room-42")
    """
    group, tenant_scope = _push_group(view_path, scope, tenant)
    channel_layer = get_channel_layer()
    message = _server_push_message(state, handler, payload, group, tenant_scope)
    async_to_sync(channel_layer.group_send)(group, message)


async def apush_to_view(
    view_path: str,
    *,
    state: Optional[dict[str, Any]] = None,
    handler: Optional[str] = None,
    payload: Optional[dict[str, Any]] = None,
    scope: Optional[PushScope] = None,
    tenant: Any = AMBIENT_TENANT,
) -> None:
    """
    Async version of :func:`push_to_view`.

    Use from async contexts (async views, async Celery tasks, etc.).
    ``scope`` and ``tenant`` work as in :func:`push_to_view`.

    Raises:
        ValueError: If view_path is not a valid dotted Python path, or scope
            is an empty string.
        TypeError: If scope is not a str or an int.
    """
    group, tenant_scope = _push_group(view_path, scope, tenant)
    channel_layer = get_channel_layer()
    message = _server_push_message(state, handler, payload, group, tenant_scope)
    await channel_layer.group_send(group, message)
