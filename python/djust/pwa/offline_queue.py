"""Changes made without a network connection, kept in the browser and sent later (#4531).

The browser half (``52b-offline-queue.ts``) keeps an event the user triggered
while offline in IndexedDB. When the connection is back it sends the event
again under its own name, with an ``_offline`` entry beside the parameters. The
event then takes the path every event takes, on every transport: event name
checks, ``@permission_required``, object permissions, ``@rate_limit`` and
parameter validation all apply. What this module adds runs directly around the
handler, after those checks: the handler must be marked ``@offline_safe``, the
change must belong to the signed-in user, it is applied once, and a change made
against an older version goes to :meth:`OfflineQueueMixin.handle_offline_conflict`.

Usage::

    from djust import LiveView, OfflineQueueMixin, event_handler, offline_safe

    class TaskView(OfflineQueueMixin, LiveView):
        template_name = "task.html"

        def get_offline_version(self):
            return self.get_object().version

        @offline_safe
        @event_handler
        def set_done(self, task_id: int, done: bool):
            ...

and in the template, around the controls that may be used offline::

    <div dj-offline-queue="{{ offline_queue }}">...</div>
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import logging
import re
import types
from datetime import timedelta
from enum import Enum
from typing import Any, Callable, Dict, FrozenSet, Optional, Sequence, Tuple, TypeVar, Union

from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.utils.crypto import salted_hmac

from .._class_snapshot import namespace
from .._internal.exposure.diagnostics import log_failure
from .._internal.exposure.core import ProviderContract
from .._internal.exposure.providers import provide_context

logger = logging.getLogger(__name__)

_F = TypeVar("_F", bound=Callable[..., Any])

#: The one name the mixin adds to the template context.
OFFLINE_QUEUE_PROVIDER = ProviderContract(
    "djust.offline_queue", rendered=frozenset({"offline_queue"})
)

#: The push event that tells the browser how a queued change ended.
RESULT_EVENT = "djust:offline-result"

_ID = re.compile(r"[A-Za-z0-9-]{8,64}\Z")
#: How long a change counts as being applied when its process never reports back.
_RUNNING_SECONDS = 600


class OfflineConflictResolution(str, Enum):
    """What :meth:`OfflineQueueMixin.handle_offline_conflict` may answer."""

    APPLY = "apply"
    REJECT = "reject"
    RETRY = "retry"


class OfflineConflictError(Exception):
    """Raised by an ``@offline_safe`` handler that finds its change out of date.

    While a queued change is applied, it leads to
    :meth:`OfflineQueueMixin.handle_offline_conflict` with this ``reason``.
    Raise it before changing anything: the handler may be called again.
    """

    def __init__(self, reason: str = "handler_conflict") -> None:
        super().__init__(reason)
        self.reason = reason


def offline_safe(func: _F) -> _F:
    """Allow an ``@event_handler`` to be queued offline and applied later.

    Works above or below ``@event_handler``. Mark only handlers that take
    what they need as parameters: the view may have been rebuilt since the
    user acted.
    """
    setattr(func, "_djust_offline_safe", True)
    return func


def is_offline_safe(func: Any) -> bool:
    """Whether ``func`` was marked with :func:`offline_safe`."""
    return bool(getattr(func, "_djust_offline_safe", False))


class OfflineQueueMixin:
    """Lets the browser queue a view's ``@offline_safe`` events while offline.

    Put it before ``LiveView`` in the base class list, and put
    ``dj-offline-queue="{{ offline_queue }}"`` in the template.
    """

    #: Names of handlers that may be queued, beside those marked ``@offline_safe``.
    offline_safe_events: Sequence[str] = ()
    #: The answer to a conflict when ``handle_offline_conflict`` is not overridden.
    offline_conflict_strategy: Union[str, OfflineConflictResolution] = (
        OfflineConflictResolution.REJECT
    )
    #: A change older than this is dropped by the browser instead of sent.
    offline_max_age: timedelta = timedelta(days=7)

    _djust_context_providers = (OFFLINE_QUEUE_PROVIDER,)
    _djust_offline_safe_decorated: FrozenSet[str] = frozenset()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Collected once, when the class is defined: no request walks a class
        # dictionary (free-threaded Python).
        cls._djust_offline_safe_decorated = frozenset(
            name
            for base in cls.__mro__
            if base is not object
            for name, value in namespace(base).items()
            if not name.startswith("_") and is_offline_safe(value)
        )

    def get_offline_safe_events(self) -> FrozenSet[str]:
        """The handler names that may be queued offline."""
        return self._djust_offline_safe_decorated | frozenset(
            name for name in self.offline_safe_events if name and not name.startswith("_")
        )

    def get_offline_version(self) -> Any:
        """The version of the data this page shows, or ``None`` for no check.

        Return something that changes with every saved change and that JSON can
        hold, such as a counter or ``self.object.updated_at``. A queued change
        carries the version the user saw; when it differs from the current one,
        ``handle_offline_conflict`` decides.
        """
        return None

    def handle_offline_conflict(
        self,
        *,
        event: str,
        params: Dict[str, Any],
        base_version: Any,
        current_version: Any,
        mutation_id: str,
        reason: str = "version_mismatch",
    ) -> Union[str, OfflineConflictResolution, Dict[str, Any]]:
        """Decide about a queued change that was made against older data.

        Return ``"reject"`` (the default) to drop it and undo its optimistic
        display, ``"apply"`` to run the handler anyway, ``{"action": "apply",
        "params": merged}`` to run it with other parameters, or ``"retry"`` to
        have the browser send it again later. A dictionary may also carry a
        ``"message"``, which the browser event passes on.

        ``base_version`` comes from the browser and can be any JSON value: use it
        to compare, not to trust.
        """
        return self.offline_conflict_strategy

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        """Add ``offline_queue``, the value of the ``dj-offline-queue`` attribute."""
        context: Dict[str, Any] = super().get_context_data(**kwargs)  # type: ignore[misc]
        config = {
            "events": sorted(self.get_offline_safe_events()),
            "user": _user_token(self),
            "version": _version(self),
            "max_age": int(self.offline_max_age.total_seconds()),
        }
        provide_context(
            self,
            context,
            OFFLINE_QUEUE_PROVIDER.name,
            "offline_queue",
            json.dumps(config, sort_keys=True),
        )
        return context


def _user_token(view: Any) -> str:
    """Names the signed-in user to the browser without showing the user's id."""
    user = getattr(getattr(view, "request", None), "user", None)
    signed_in = user is not None and getattr(user, "is_authenticated", False)
    who = "user:%s" % user.pk if signed_in and user is not None else "anonymous"
    return str(salted_hmac("djust.offline_queue", who, algorithm="sha256").hexdigest())[:32]


def _version(view: Any) -> Any:
    """The view's version as the browser sends it back: after a trip through JSON."""
    return json.loads(json.dumps(view.get_offline_version(), cls=DjangoJSONEncoder))


class _Replay:
    """One queued change on its way through a handler.

    The steps are synchronous, because they call the application's own hooks
    and the cache; :func:`replayed` runs them in a thread for an async handler.
    """

    def __init__(self, view: Any, handler: Callable[..., Any], event: str, meta: Any) -> None:
        meta = meta if isinstance(meta, dict) else {}
        raw_id = meta.get("id")
        self.view = view
        self.handler = handler
        self.event = event
        self.id = raw_id if isinstance(raw_id, str) and _ID.match(raw_id) else ""
        self.user = meta.get("user")
        self.base = meta.get("base")
        self.resolved = False
        self.key = ""

    def answer(self, status: str, **extra: Any) -> None:
        self.view.push_event(
            RESULT_EVENT, {"id": self.id, "event": self.event, "status": status, **extra}
        )

    def begin(
        self, args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> Optional[Tuple[Tuple[Any, ...], Dict[str, Any]]]:
        """The arguments to call the handler with, or ``None`` when it must not run."""
        view = self.view
        if (
            not self.id
            or not isinstance(view, OfflineQueueMixin)
            or self.event not in view.get_offline_safe_events()
        ):
            self.answer("rejected", reason="not_allowed")
            return None
        if self.user != _user_token(view):
            self.answer("rejected", reason="different_user")
            return None
        if not self._claim():
            return None
        try:
            if self.base is None:
                return args, kwargs
            current = _version(view)
            if current is None or current == self.base:
                return args, kwargs
            return self.conflict("version_mismatch", args, kwargs, current)
        except BaseException:
            self._store("failed")
            raise

    def _claim(self) -> bool:
        """Take this change for this call; answer the browser when it is taken already."""
        cls = type(self.view)
        scope = "%s.%s" % (getattr(cls, "__module__", ""), cls.__qualname__)
        digest = hashlib.sha256(("%s|%s|%s" % (self.user, scope, self.id)).encode()).hexdigest()
        self.key = "djust:offline:" + digest
        try:
            if cache.add(self.key, {"state": "running"}, _RUNNING_SECONDS):
                return True
            earlier = cache.get(self.key) or {"state": "running"}
        except Exception as exc:
            # Without the record of applied changes, a second copy could run.
            log_failure(logger, exc, "Offline queue: the cache did not answer")
            self.answer("retry", reason="unavailable")
            return False
        if earlier["state"] == "done":
            self.answer("duplicate", version=earlier.get("version"))
        elif earlier["state"] == "failed":
            self.answer("rejected", reason="handler_error")
        else:
            self.answer("retry", reason="running")
        return False

    def _store(self, state: str, version: Any = None) -> None:
        # Longer than the browser keeps a change, so every copy meets the record.
        keep = int(self.view.offline_max_age.total_seconds()) + 86400
        try:
            cache.set(self.key, {"state": state, "version": version}, keep)
        except Exception as exc:
            log_failure(logger, exc, "Offline queue: could not record a change as %s", state)

    def _release(self) -> None:
        try:
            cache.delete(self.key)
        except Exception as exc:
            log_failure(logger, exc, "Offline queue: could not release a change")

    def conflict(
        self, reason: str, args: Tuple[Any, ...], kwargs: Dict[str, Any], current: Any
    ) -> Optional[Tuple[Tuple[Any, ...], Dict[str, Any]]]:
        """Ask the view about a conflict; the arguments to go on with, or ``None``."""
        if self.resolved:
            # The handler refused the change the view had just decided to apply.
            action, params, message = "reject", None, ""
        else:
            self.resolved = True
            action, params, message = _decision(
                self.view.handle_offline_conflict(
                    event=self.event,
                    params=_named(self.handler, args, kwargs),
                    base_version=self.base,
                    current_version=current,
                    mutation_id=self.id,
                    reason=reason,
                )
            )
        if action == "apply":
            if params is None:
                return args, kwargs
            from ..validation import validate_handler_params, validated_call_arguments

            validation = validate_handler_params(self.handler, params, self.event)
            if validation["valid"]:
                merged_args, merged_kwargs = validated_call_arguments(validation)
                return tuple(merged_args), dict(merged_kwargs)
            logger.error(
                "Offline queue: handle_offline_conflict() of %s returned parameters "
                "the handler does not accept",
                type(self.view).__name__,
            )
        # Nothing was applied, so the same change may come again.
        self._release()
        self.answer(
            "retry" if action == "retry" else "rejected",
            reason=reason,
            message=message,
            version=current,
        )
        return None

    def refused(
        self, error: OfflineConflictError, args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> Optional[Tuple[Tuple[Any, ...], Dict[str, Any]]]:
        """The handler itself reported a conflict."""
        return self.conflict(error.reason, args, kwargs, _version(self.view))

    def failed(self) -> None:
        """The handler raised: it may have changed something, so it never runs again."""
        self._store("failed")

    def done(self) -> None:
        """The handler returned: remember it before anything else can go wrong."""
        self._store("done")
        version = _version(self.view)
        if version is not None:
            self._store("done", version)
        self.answer("applied", version=version)


def _decision(decision: Any) -> Tuple[str, Optional[Dict[str, Any]], str]:
    """``(action, parameters or None, message)`` from a ``handle_offline_conflict`` answer."""
    params: Optional[Dict[str, Any]] = None
    message = ""
    if isinstance(decision, dict):
        raw = decision.get("params")
        params = dict(raw) if isinstance(raw, dict) else None
        message = str(decision.get("message") or "")
        decision = decision.get("action")
    action = decision.value if isinstance(decision, OfflineConflictResolution) else decision
    return (action if action in ("apply", "retry") else "reject"), params, message


def _named(
    handler: Callable[..., Any], args: Tuple[Any, ...], kwargs: Dict[str, Any]
) -> Dict[str, Any]:
    """The call's arguments by parameter name."""
    bound = inspect.signature(handler).bind(*args, **kwargs)
    named: Dict[str, Any] = {}
    for name, value in bound.arguments.items():
        kind = bound.signature.parameters[name].kind
        if kind is inspect.Parameter.VAR_KEYWORD:
            named.update(value)
        else:
            named[name] = value
    return named


def replayed(
    view: Any, handler: Callable[..., Any], event: str, meta: Any, plain: Callable[..., Any]
) -> Callable[..., Any]:
    """``handler`` as it runs for a queued change, bound to ``view`` like the handler.

    Every transport calls this after its own checks of the event. ``plain`` is
    the handler as the view declares it, whose signature merged parameters are
    validated against.
    """
    replay = _Replay(view, plain, event, meta)

    if inspect.iscoroutinefunction(handler):
        from ..sync_turn import sync_step

        async def step(fn: Callable[..., Any], *args: Any) -> Any:
            return await sync_to_async(sync_step(view, "event", fn))(*args)

        @functools.wraps(handler)
        async def acall(owner: Any, *args: Any, **kwargs: Any) -> None:
            call = await step(replay.begin, args, kwargs)
            while call is not None:
                try:
                    await handler(*call[0], **call[1])
                except OfflineConflictError as error:
                    call = await step(replay.refused, error, *call)
                    continue
                except BaseException:
                    await step(replay.failed)
                    raise
                await step(replay.done)
                return

        return types.MethodType(acall, view)

    @functools.wraps(handler)
    def call_sync(owner: Any, *args: Any, **kwargs: Any) -> None:
        call = replay.begin(args, kwargs)
        while call is not None:
            try:
                handler(*call[0], **call[1])
            except OfflineConflictError as error:
                call = replay.refused(error, *call)
                continue
            except BaseException:
                replay.failed()
                raise
            replay.done()
            return

    return types.MethodType(call_sync, view)


__all__ = [
    "OFFLINE_QUEUE_PROVIDER",
    "OfflineConflictError",
    "OfflineConflictResolution",
    "OfflineQueueMixin",
    "is_offline_safe",
    "offline_safe",
]
