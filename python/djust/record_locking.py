"""Presence-aware record locking and live editors indicator for :class:`~djust.generic.LiveUpdateView` (#4531).

Provides :class:`RecordLockMixin`, a drop-in mixin placed before
:class:`~djust.generic.LiveUpdateView` (or any ``ModelFormMixin`` / ``LiveView``
exposing ``self.object``)::

    from djust import LiveUpdateView, RecordLockMixin

    class EditArticleView(RecordLockMixin, LiveUpdateView):
        model = Article
        fields = ["title", "body"]
        record_lock_mode = "advisory"   # or "exclusive"

Features:

- Automatic tenant-scoped, per-record presence key
  (``record_lock:<app>.<model>:<pk>``) with scoped broadcasts so only peers
  viewing the same record are notified.
- Advisory mode (default): shows live editors (``"Alice is editing this record"``)
  and optional field-level focus indicators without blocking edits.
- Exclusive mode: grants the edit lock to the first editor (or whoever invoked
  :meth:`take_over_lock` when ``allow_lock_takeover = True``), blocks saves by
  non-holders in :meth:`form_valid`, and renders a read-only alert banner with
  an accessible takeover button.
- Multi-process safe out of the box when :class:`~djust.backends.redis.RedisPresenceBackend`
  is configured, with automatic release on disconnect and timeout cleanup for
  crashed tabs.
- Explicit-exposure safe (ADR-038): publishes render-only ``record_lock`` context
  via :data:`RECORD_LOCK_PROVIDER`.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional

from ._exposure import ProviderContract
from ._exposure_providers import provide_context
from .decorators import event_handler
from .presence import PresenceManager, PresenceMixin, tenant_scoped_presence_key

logger = logging.getLogger(__name__)

#: ADR-038 render-only context contract for record-lock banner data.
RECORD_LOCK_PROVIDER = ProviderContract(
    "djust.record_lock",
    rendered=frozenset({"record_lock"}),
)

_SAFE_FIELD_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{0,64}$")
_VALID_LOCK_MODES = frozenset({"advisory", "exclusive"})


def format_editors_message(
    other_editors: List[Dict[str, Any]],
    *,
    mode: str = "advisory",
    lock_holder: Optional[Dict[str, Any]] = None,
    locked_by_other: bool = False,
) -> str:
    """Build a human-readable status message for active peer editors."""
    if not other_editors:
        return ""
    names = [str(e.get("name") or "Someone") for e in other_editors]
    if len(names) == 1:
        who = names[0]
        verb = "is"
    elif len(names) == 2:
        who = f"{names[0]} and {names[1]}"
        verb = "are"
    else:
        rest = len(names) - 2
        noun = "other" if rest == 1 else "others"
        who = f"{names[0]}, {names[1]}, and {rest} {noun}"
        verb = "are"

    if mode == "exclusive":
        if locked_by_other:
            holder_name = str((lock_holder or {}).get("name") or names[0])
            if len(names) == 1:
                return f"{holder_name} is editing this record (read-only)"
            return f"{who} {verb} on this record — locked by {holder_name} (read-only)"
        return f"{who} {verb} viewing this record (you hold the edit lock)"

    if len(names) == 1 and other_editors[0].get("editing_field"):
        return f"{who} is editing {other_editors[0]['editing_field']}"
    return f"{who} {verb} editing this record"


class RecordLockMixin(PresenceMixin):
    """Drop-in presence-aware record locking and live-editors mixin for ``LiveUpdateView``.

    Place ``RecordLockMixin`` **before** ``LiveUpdateView`` (or ``LiveView``)::

        class ArticleEditView(RecordLockMixin, LiveUpdateView):
            model = Article
            fields = ["title", "body"]
            record_lock_mode = "exclusive"   # or "advisory" (default)
    """

    #: ``"advisory"`` shows live editors without blocking saves; ``"exclusive"``
    #: allows only the current lock holder to submit and blocks concurrent saves.
    record_lock_mode: str = "advisory"
    #: Whether another authorized editor may take over an exclusive lock.
    allow_lock_takeover: bool = True
    #: Prefix for auto-derived per-record presence keys.
    record_lock_prefix: str = "record_lock"
    #: Scope broadcasts strictly to peers on the same record (#3095).
    presence_broadcast_scoped: Optional[bool] = True

    _djust_context_providers = (RECORD_LOCK_PROVIDER,)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        mode = getattr(cls, "record_lock_mode", "advisory")
        if mode not in _VALID_LOCK_MODES:
            raise ValueError(
                f"{cls.__name__}.record_lock_mode must be one of "
                f"{sorted(_VALID_LOCK_MODES)}, got {mode!r}"
            )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._record_editing_field: str = ""
        self._record_lock_priority: float = 0.0
        self._record_lock_revision: int = 0
        self._record_lock_snapshot: Dict[str, Any] = self._empty_lock_state()

    def _empty_lock_state(self) -> Dict[str, Any]:
        return {
            "editors": [],
            "other_editors": [],
            "lock_holder": None,
            "is_lock_holder": True,
            "locked_by_other": False,
            "mode": self.record_lock_mode,
            "message": "",
            "can_take_over": False,
            "editor_count": 0,
        }

    # -- key & metadata hooks -------------------------------------------------

    def get_record_lock_key(self) -> Optional[str]:
        """Derive a tenant-scoped presence key for ``self.object``, or ``None``."""
        obj = getattr(self, "object", None)
        if obj is None:
            return None
        pk = getattr(obj, "pk", None)
        if pk is None:
            return None
        meta = getattr(obj, "_meta", None)
        if meta is not None:
            model_label = f"{meta.app_label}.{meta.model_name}"
        else:
            model_label = type(obj).__name__.lower()
        raw_key = f"{self.record_lock_prefix}:{model_label}:{pk}"
        return tenant_scoped_presence_key(self, raw_key)

    def get_presence_key(self) -> str:
        """Use explicit ``presence_key`` when set, else derive from ``self.object``."""
        if self.presence_key:
            return super().get_presence_key()
        derived = self.get_record_lock_key()
        if derived is not None:
            return derived
        return super().get_presence_key()

    def get_editor_display_name(self) -> str:
        """Display name shown to peers on the same record (never exposes secrets/emails)."""
        request = getattr(self, "request", None)
        user = getattr(request, "user", None) if request is not None else None
        if user is not None and getattr(user, "is_authenticated", False):
            full_name = ""
            get_full_name = getattr(user, "get_full_name", None)
            if callable(get_full_name):
                full_name = str(get_full_name() or "").strip()
            if full_name:
                return full_name
            get_username = getattr(user, "get_username", None)
            if callable(get_username):
                uname = str(get_username() or "").strip()
                if uname:
                    return uname
            return str(getattr(user, "username", "") or f"User {getattr(user, 'pk', '')}").strip()
        return "Anonymous editor"

    def get_editor_meta(self) -> Dict[str, Any]:
        """Peer-visible metadata attached to this editor's presence record."""
        return {
            "name": self.get_editor_display_name(),
            "editing_field": self._record_editing_field,
            "lock_priority": self._record_lock_priority,
        }

    def can_take_over_lock(self) -> bool:
        """Whether the current user may take over an exclusive lock.

        Override to restrict takeover (for example, to staff or record owners).
        """
        return bool(self.allow_lock_takeover)

    # -- lifecycle integration ------------------------------------------------

    def mount(self, request: Any, **kwargs: Any) -> None:
        super_mount = getattr(super(), "mount", None)
        if callable(super_mount):
            super_mount(request, **kwargs)
        # Only track after super().mount() has resolved & authorized self.object.
        if getattr(self, "object", None) is not None:
            self.track_presence(meta=self.get_editor_meta())
            self._refresh_record_lock_state()

    def get_record_lock_state(self) -> Dict[str, Any]:
        """Compute current live editors and lock ownership from the presence backend."""
        if getattr(self, "object", None) is None and not self.presence_key:
            return self._empty_lock_state()

        my_id = self._presence_user_id or self.get_presence_user_id()
        presences = self.list_presences()

        editors: List[Dict[str, Any]] = []
        for record in presences:
            uid = str(record.get("id", ""))
            raw_meta = record.get("meta")
            meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            try:
                joined_at = float(record.get("joined_at", 0.0))
            except (TypeError, ValueError):
                joined_at = 0.0
            try:
                priority = float(meta.get("lock_priority", 0.0))
            except (TypeError, ValueError):
                priority = 0.0
            editors.append(
                {
                    "id": uid,
                    "name": str(meta.get("name") or "Editor"),
                    "joined_at": joined_at,
                    "editing_field": str(meta.get("editing_field") or ""),
                    "lock_priority": priority,
                    "is_self": uid == my_id,
                }
            )

        # Deterministic lock holder: highest explicit takeover priority wins;
        # otherwise earliest joined_at (oldest active editor) wins.
        lock_holder: Optional[Dict[str, Any]] = None
        if editors:
            prioritized = [e for e in editors if e["lock_priority"] > 0.0]
            if prioritized:
                lock_holder = max(prioritized, key=lambda e: (e["lock_priority"], e["id"]))
            else:
                lock_holder = min(editors, key=lambda e: (e["joined_at"], e["id"]))

        other_editors = [e for e in editors if not e["is_self"]]
        is_lock_holder = lock_holder is None or bool(lock_holder["is_self"])
        locked_by_other = bool(
            self.record_lock_mode == "exclusive" and lock_holder is not None and not is_lock_holder
        )
        can_take_over = bool(locked_by_other and self.can_take_over_lock())
        message = format_editors_message(
            other_editors,
            mode=self.record_lock_mode,
            lock_holder=lock_holder,
            locked_by_other=locked_by_other,
        )

        return {
            "editors": editors,
            "other_editors": other_editors,
            "lock_holder": lock_holder,
            "is_lock_holder": is_lock_holder,
            "locked_by_other": locked_by_other,
            "mode": self.record_lock_mode,
            "message": message,
            "can_take_over": can_take_over,
            "editor_count": len(editors),
        }

    def _refresh_record_lock_state(self) -> Dict[str, Any]:
        """Refresh cached lock snapshot and bump revision on change for VDOM diffing."""
        new_state = self.get_record_lock_state()
        if new_state != self._record_lock_snapshot:
            self._record_lock_snapshot = new_state
            self._record_lock_revision += 1
        return new_state

    def _update_own_presence_meta(self) -> None:
        """Persist updated editor metadata (takeover priority / focused field) and notify peers."""
        if (
            not self._presence_tracked
            or not self._presence_user_id
            or not self._presence_connection_id
        ):
            return
        presence_key = self._tracked_presence_key()
        meta = self.get_editor_meta()
        self._presence_meta = meta
        PresenceManager.join_connection(
            presence_key, self._presence_user_id, self._presence_connection_id, meta
        )
        self._refresh_record_lock_state()
        self._broadcast_presence_change()

    # -- event handlers & save guard ------------------------------------------

    @event_handler
    def _on_presence_change(self, **kwargs: Any) -> None:
        super()._on_presence_change(**kwargs)
        self._refresh_record_lock_state()

    @event_handler
    def take_over_lock(self, **kwargs: Any) -> None:
        """Claim the exclusive edit lock when authorized (``dj-click="take_over_lock"``)."""
        if not self.can_take_over_lock():
            self.error_message = "You do not have permission to take over this edit lock."
            return
        current = self.get_record_lock_state()
        max_existing = max((e["lock_priority"] for e in current["editors"]), default=0.0)
        self._record_lock_priority = max(time.time(), max_existing + 0.001)
        self._update_own_presence_meta()
        if getattr(self, "error_message", None):
            self.error_message = ""
        push = getattr(self, "push_event", None)
        if callable(push):
            push("record_lock:acquired", {"holder": self.get_editor_display_name()})

    @event_handler
    def set_editing_field(self, field: str = "", **kwargs: Any) -> None:
        """Record which form field this editor currently focuses (``dj-focus="set_editing_field"``)."""
        clean = str(field or "").strip()
        if not _SAFE_FIELD_NAME_RE.match(clean):
            clean = ""
        if clean == self._record_editing_field:
            return
        self._record_editing_field = clean
        self._update_own_presence_meta()

    def form_valid(self, form: Any) -> Any:
        """Guard saves in ``exclusive`` mode when another editor holds the lock."""
        if self.record_lock_mode == "exclusive":
            state = self._refresh_record_lock_state()
            if state["locked_by_other"]:
                holder = (state["lock_holder"] or {}).get("name") or "Another editor"
                self.error_message = (
                    f"Cannot save: {holder} currently holds the edit lock on this record."
                )
                push = getattr(self, "push_event", None)
                if callable(push):
                    push(
                        "record_lock:blocked",
                        {"holder": holder, "message": self.error_message},
                    )
                return None
        return super().form_valid(form)  # type: ignore[misc]

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        context = super().get_context_data(**kwargs)
        lock_state = self._refresh_record_lock_state()
        provide_context(self, context, RECORD_LOCK_PROVIDER.name, "record_lock", lock_state)
        return context


__all__ = [
    "RECORD_LOCK_PROVIDER",
    "RecordLockMixin",
    "format_editors_message",
]
