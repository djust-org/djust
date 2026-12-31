"""IndexedDB offline mutation queue replay and conflict handling for LiveView (#4531).

Pairs the browser's IndexedDB offline mutation queue (``52b-offline-queue.js``)
and optimistic local rollback (``55-local-bindings.js``) with server-side
allowlisted replay, idempotency deduplication, typed parameter validation, and
a customizable server conflict callback.

Usage::

    from djust import LiveView, OfflineQueueMixin, offline_safe, event_handler, state

    class TaskBoardView(OfflineQueueMixin, LiveView):
        template_name = "tasks.html"
        version = state(1)

        def get_offline_version(self):
            return self.version

        @offline_safe
        @event_handler
        def toggle_task(self, task_id: int, done: bool):
            ...
            self.version += 1

        def handle_offline_conflict(
            self, *, event, params, base_version, current_version, mutation_id, reason=""
        ):
            # Return "apply", {"action": "apply", "params": merged}, "reject", or "retry"
            return "reject"
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from enum import Enum
from typing import Any, Callable, Dict, FrozenSet, Optional, Sequence, Tuple, TypeVar, Union

from .._class_snapshot import namespace
from .._exposure import ProviderContract
from .._exposure_providers import provide_context
from ..decorators import event_handler
from ..validation import validate_handler_params, validated_call_arguments

logger = logging.getLogger(__name__)

_F = TypeVar("_F", bound=Callable[..., Any])

#: ADR-038 render-only context contract for offline queue configuration.
OFFLINE_QUEUE_PROVIDER = ProviderContract(
    "djust.offline_queue",
    rendered=frozenset({"offline_queue_config"}),
)

_MAX_MUTATION_ID_LEN = 128


class OfflineConflictResolution(str, Enum):
    """Supported outcomes returned by :meth:`OfflineQueueMixin.handle_offline_conflict`."""

    APPLY = "apply"
    REJECT = "reject"
    RETRY = "retry"


class OfflineConflictError(Exception):
    """Raised by an ``@offline_safe`` handler to signal a replay conflict.

    :meth:`OfflineQueueMixin.offline_replay` catches this exception and
    delegates to :meth:`~OfflineQueueMixin.handle_offline_conflict` so the
    view can choose to apply, merge, retry, or reject & roll back optimistic
    client state.
    """

    def __init__(
        self, reason: str = "handler_conflict", *, details: Optional[Dict[str, Any]] = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details: Dict[str, Any] = details or {}


def offline_safe(func: _F) -> _F:
    """Mark an ``@event_handler`` as safe for client offline queueing and reconnect replay.

    Stackable in either order with ``@event_handler``::

        @offline_safe
        @event_handler
        def toggle_like(self, item_id: int): ...

    Only handlers marked with ``@offline_safe`` (or listed in
    ``OfflineQueueMixin.offline_safe_events``) are accepted by
    :meth:`OfflineQueueMixin.offline_replay`.
    """
    setattr(func, "_djust_offline_safe", True)
    return func


def is_offline_safe(func: Any) -> bool:
    """Return ``True`` if ``func`` was decorated with :func:`offline_safe`."""
    return bool(getattr(func, "_djust_offline_safe", False))


def _normalize_conflict_decision(
    decision: Union[str, OfflineConflictResolution, Dict[str, Any], None],
    fallback_params: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], str]:
    """Normalize a ``handle_offline_conflict`` return value to ``(action, params, message)``."""
    if isinstance(decision, OfflineConflictResolution):
        return decision.value, fallback_params, ""
    if isinstance(decision, str):
        action = decision.strip().lower()
        if action in ("apply", "reject", "retry"):
            return action, fallback_params, ""
        return "reject", fallback_params, ""
    if isinstance(decision, dict):
        raw_action = decision.get("action", "reject")
        action = (
            raw_action.value
            if isinstance(raw_action, OfflineConflictResolution)
            else str(raw_action or "reject").strip().lower()
        )
        if action not in ("apply", "reject", "retry"):
            action = "reject"
        merged_params = decision.get("params")
        params = (
            {k: v for k, v in merged_params.items() if isinstance(k, str) and not k.startswith("_")}
            if isinstance(merged_params, dict)
            else fallback_params
        )
        message = str(decision.get("message") or "")
        return action, params, message
    return "reject", fallback_params, ""


class OfflineQueueMixin:
    """Server half of the IndexedDB offline mutation queue and conflict callback (#4531).

    Place ``OfflineQueueMixin`` **before** ``LiveView`` in the base class list.
    """

    #: Explicit event names allowed for offline queueing & replay (in addition
    #: to methods decorated with ``@offline_safe``).
    offline_safe_events: Sequence[str] = ()
    #: Default conflict decision when ``handle_offline_conflict`` is not overridden.
    offline_conflict_strategy: Union[str, OfflineConflictResolution] = (
        OfflineConflictResolution.REJECT
    )
    #: Maximum number of replayed ``mutation_id`` values remembered per view for
    #: idempotency deduplication.
    offline_max_dedup: int = 256

    _djust_context_providers = (OFFLINE_QUEUE_PROVIDER,)
    _djust_offline_safe_decorated: FrozenSet[str] = frozenset()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Precompute decorated handler names at class-definition time so
        # request-path calls never iterate ``cls.__dict__`` (PEP 703 / 3.14t).
        found = set()
        for base in cls.__mro__:
            if base is object:
                continue
            for attr_name, attr_val in namespace(base).items():
                if not attr_name.startswith("_") and is_offline_safe(attr_val):
                    found.add(attr_name)
        cls._djust_offline_safe_decorated = frozenset(found)

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._applied_offline_mutations: "OrderedDict[str, float]" = OrderedDict()

    # -- allowlist & versioning hooks -----------------------------------------

    def get_offline_safe_events(self) -> FrozenSet[str]:
        """Return the set of handler names permitted for offline queueing and replay."""
        explicit = {
            str(name)
            for name in (self.offline_safe_events or ())
            if isinstance(name, str) and name and not name.startswith("_")
        }
        return self._djust_offline_safe_decorated | frozenset(explicit)

    def get_offline_version(self) -> Any:
        """Return a JSON-serializable version token for optimistic conflict detection.

        Override to return a monotonic counter, timestamp, or ETag (for example,
        ``self.version`` or ``self.object.updated_at.isoformat()``). Returning
        ``None`` disables automatic version-mismatch checks (handlers may still
        raise :class:`OfflineConflictError`).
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
        """Resolve an offline replay conflict.

        Return one of:

        - ``"reject"`` / :attr:`OfflineConflictResolution.REJECT` (default):
          reject the mutation and roll back optimistic client state.
        - ``"apply"`` / :attr:`OfflineConflictResolution.APPLY`:
          proceed to apply the mutation anyway.
        - ``{"action": "apply", "params": merged_params}``:
          apply with server-merged parameters.
        - ``"retry"`` / :attr:`OfflineConflictResolution.RETRY`:
          keep the mutation queued on the client for a subsequent retry.
        """
        return self.offline_conflict_strategy

    def get_offline_queue_config(self) -> Dict[str, Any]:
        """Client configuration pushed on mount and provided in template context."""
        return {
            "events": sorted(self.get_offline_safe_events()),
            "version": self.get_offline_version(),
        }

    # -- lifecycle & replay ---------------------------------------------------

    def mount(self, request: Any, **kwargs: Any) -> None:
        super_mount = getattr(super(), "mount", None)
        if callable(super_mount):
            super_mount(request, **kwargs)
        self._push_offline_config()

    def _push_offline_config(self) -> None:
        push = getattr(self, "push_event", None)
        if callable(push):
            push("offline_queue:config", self.get_offline_queue_config())

    def _remember_mutation(self, mutation_id: str, queued_at: float) -> None:
        self._applied_offline_mutations[mutation_id] = queued_at
        self._applied_offline_mutations.move_to_end(mutation_id)
        limit = max(1, int(self.offline_max_dedup))
        while len(self._applied_offline_mutations) > limit:
            self._applied_offline_mutations.popitem(last=False)

    def _emit_offline_event(self, event: str, payload: Dict[str, Any]) -> None:
        push = getattr(self, "push_event", None)
        if callable(push):
            push(event, payload)

    def _invoke_typed_handler(
        self, handler: Callable[..., Any], params: Dict[str, Any]
    ) -> Optional[str]:
        """Validate ``params`` against ``handler``'s signature and invoke it.

        Returns an error string on validation failure, or ``None`` on success.
        """
        validation = validate_handler_params(
            handler,
            params,
            handler.__name__,
            coerce=True,
        )
        if not validation.get("valid", False):
            return str(validation.get("error") or "Invalid parameters")
        pos_args, kw_args = validated_call_arguments(validation)
        handler(*pos_args, **kw_args)
        return None

    @event_handler
    def offline_replay(
        self,
        mutation_id: str = "",
        event: str = "",
        params: Any = None,
        base_version: Any = None,
        queued_at: float = 0.0,
        **kwargs: Any,
    ) -> None:
        """Replay a single queued offline mutation with allowlist, dedup, and conflict checks."""
        if (
            not isinstance(mutation_id, str)
            or not mutation_id
            or len(mutation_id) > _MAX_MUTATION_ID_LEN
        ):
            self._emit_offline_event(
                "offline_queue:conflict",
                {
                    "mutation_id": str(mutation_id)[:_MAX_MUTATION_ID_LEN],
                    "event": str(event),
                    "reason": "invalid_mutation_id",
                    "action": "rollback",
                },
            )
            return

        allowed = self.get_offline_safe_events()
        if not isinstance(event, str) or event not in allowed:
            self._emit_offline_event(
                "offline_queue:conflict",
                {
                    "mutation_id": mutation_id,
                    "event": str(event),
                    "reason": "event_not_allowed",
                    "action": "rollback",
                },
            )
            return

        if mutation_id in self._applied_offline_mutations:
            self._emit_offline_event(
                "offline_queue:ack",
                {
                    "mutation_id": mutation_id,
                    "event": event,
                    "status": "duplicate",
                    "version": self.get_offline_version(),
                },
            )
            return

        handler = getattr(self, event, None)
        if not callable(handler):
            self._emit_offline_event(
                "offline_queue:conflict",
                {
                    "mutation_id": mutation_id,
                    "event": event,
                    "reason": "handler_not_found",
                    "action": "rollback",
                },
            )
            return

        clean_params: Dict[str, Any] = {}
        if isinstance(params, dict):
            clean_params = {
                k: v
                for k, v in params.items()
                if isinstance(k, str) and (k == "_args" or not k.startswith("_"))
            }

        current_version = self.get_offline_version()
        if (
            base_version is not None
            and current_version is not None
            and base_version != current_version
        ):
            decision = self.handle_offline_conflict(
                event=event,
                params=dict(clean_params),
                base_version=base_version,
                current_version=current_version,
                mutation_id=mutation_id,
                reason="version_mismatch",
            )
            action, resolved_params, message = _normalize_conflict_decision(decision, clean_params)
            if action == "reject":
                self._emit_offline_event(
                    "offline_queue:conflict",
                    {
                        "mutation_id": mutation_id,
                        "event": event,
                        "reason": "version_mismatch",
                        "message": message,
                        "base_version": base_version,
                        "current_version": current_version,
                        "action": "rollback",
                    },
                )
                return
            if action == "retry":
                self._emit_offline_event(
                    "offline_queue:retry",
                    {
                        "mutation_id": mutation_id,
                        "event": event,
                        "reason": "version_mismatch",
                        "message": message,
                        "current_version": current_version,
                    },
                )
                return
            clean_params = resolved_params

        try:
            err = self._invoke_typed_handler(handler, clean_params)
        except OfflineConflictError as conflict:
            current_version = self.get_offline_version()
            decision = self.handle_offline_conflict(
                event=event,
                params=dict(clean_params),
                base_version=base_version,
                current_version=current_version,
                mutation_id=mutation_id,
                reason=conflict.reason,
            )
            action, resolved_params, message = _normalize_conflict_decision(decision, clean_params)
            if action == "apply":
                err = self._invoke_typed_handler(handler, resolved_params)
            elif action == "retry":
                self._emit_offline_event(
                    "offline_queue:retry",
                    {
                        "mutation_id": mutation_id,
                        "event": event,
                        "reason": conflict.reason,
                        "message": message,
                        "current_version": current_version,
                    },
                )
                return
            else:
                self._emit_offline_event(
                    "offline_queue:conflict",
                    {
                        "mutation_id": mutation_id,
                        "event": event,
                        "reason": conflict.reason,
                        "message": message,
                        "base_version": base_version,
                        "current_version": current_version,
                        "action": "rollback",
                    },
                )
                return

        if err is not None:
            self._emit_offline_event(
                "offline_queue:conflict",
                {
                    "mutation_id": mutation_id,
                    "event": event,
                    "reason": "validation_error",
                    "message": err,
                    "action": "rollback",
                },
            )
            return

        self._remember_mutation(mutation_id, float(queued_at or 0.0))
        self._emit_offline_event(
            "offline_queue:ack",
            {
                "mutation_id": mutation_id,
                "event": event,
                "status": "applied",
                "version": self.get_offline_version(),
            },
        )

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        context: Dict[str, Any] = (
            super().get_context_data(**kwargs)  # type: ignore[misc]
            if hasattr(super(), "get_context_data")
            else {}
        )
        provide_context(
            self,
            context,
            OFFLINE_QUEUE_PROVIDER.name,
            "offline_queue_config",
            self.get_offline_queue_config(),
        )
        return context


__all__ = [
    "OFFLINE_QUEUE_PROVIDER",
    "OfflineConflictError",
    "OfflineConflictResolution",
    "OfflineQueueMixin",
    "is_offline_safe",
    "offline_safe",
]
