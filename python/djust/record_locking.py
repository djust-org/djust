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
  an accessible takeover button. A save is also refused, and the form reloaded,
  when the stored record is no longer the one the form was filled from.
- Multi-process safe out of the box when :class:`~djust.backends.redis.RedisPresenceBackend`
  is configured, with automatic release on disconnect and timeout cleanup for
  crashed tabs.
- Explicit-exposure safe (ADR-038): publishes render-only ``record_lock`` context
  via :data:`RECORD_LOCK_PROVIDER`.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any, Dict, List, Optional

from django.core.cache import cache
from django.db import models, router, transaction
from django.forms.models import model_to_dict

from ._internal.exposure.core import ProviderContract
from ._internal.exposure.providers import provide_context
from .decorators import event_handler
from .presence import PresenceManager, PresenceMixin, tenant_scoped_presence_key

logger = logging.getLogger(__name__)

#: ADR-038 render-only context contract for record-lock banner data.
RECORD_LOCK_PROVIDER = ProviderContract(
    "djust.record_lock",
    rendered=frozenset({"record_lock"}),
)

#: Seconds a lock claim outlives its page, so that a reconnect or a reload gets
#: it back. The same length as the default presence timeout.
CLAIM_GRACE = 60

#: Shown to peers in place of a name that is an email address.
NEUTRAL_EDITOR_NAME = "Another editor"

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


def _priority_of(record: Dict[str, Any]) -> float:
    meta = record.get("meta")
    try:
        return float(meta.get("lock_priority", 0.0)) if isinstance(meta, dict) else 0.0
    except (TypeError, ValueError):
        return 0.0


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

    #: Digest of the stored values the form was filled from (exclusive mode).
    #: Public so that it is saved and restored WITH the form input it describes,
    #: like ``ModelFormMixin.form_object_key``: an event over the HTTP fallback
    #: and a reconnected page still know which version their form shows.
    record_form_version: str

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
        self.record_form_version = ""
        self._record_editing_field: str = ""
        self._record_lock_priority: float = 0.0
        self._record_lock_revision: int = 0
        # This editor was given a lock someone else left, and has not typed since.
        self._record_lock_unclaimed_form: Optional[Dict[str, Any]] = None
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
        """Display name shown to peers on the same record.

        The full name, else the username. An email address is never shown: a site
        that uses addresses as usernames gets a neutral name. Override to choose
        another one.
        """
        name = self._account_display_name()
        return NEUTRAL_EDITOR_NAME if "@" in name else name

    def _account_display_name(self) -> str:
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
            self.record_form_version = self._stored_form_version()
            self._record_lock_priority = self._initial_lock_priority()
            self.track_presence(meta=self.get_editor_meta())
            self._refresh_record_lock_state()

    def untrack_presence(self) -> None:
        if self._presence_tracked and self._record_lock_priority > 0.0:
            cache.set(self._claim_cache_key(), self._record_lock_priority, CLAIM_GRACE)
        super().untrack_presence()

    # -- lock claims ----------------------------------------------------------
    #
    # A claim is the time at which an editor took the lock, and the latest claim
    # present on the record holds it. An editor who gets the lock because the
    # holder left claims it only once they type: until then a holder who merely
    # lost the connection comes back to their own lock.

    def _claim_cache_key(self) -> str:
        raw = f"{self._tracked_presence_key()}|{self._presence_user_id or self.get_presence_user_id()}"
        return "djust:record_lock:" + hashlib.sha256(raw.encode()).hexdigest()

    def _initial_lock_priority(self) -> float:
        """This user's claim from another tab or a page closed moments ago, or a first claim."""
        if self.record_lock_mode != "exclusive":
            return 0.0
        my_id = self.get_presence_user_id()
        records = self.list_presences()
        for record in records:
            if str(record.get("id", "")) == my_id:
                return _priority_of(record)
        kept = cache.get(self._claim_cache_key())
        if isinstance(kept, float):
            return kept
        return 0.0 if records else time.time()

    def _claim_lock(self, editors: List[Dict[str, Any]]) -> None:
        highest = max((e["lock_priority"] for e in editors), default=0.0)
        self._record_lock_priority = max(time.time(), highest + 0.001)
        self._record_lock_unclaimed_form = None

    # -- the record behind the form -------------------------------------------

    def _stored_form_version(self, *, for_update: bool = False) -> str:
        """Digest of what the form edits, as the database holds it now.

        Read again rather than taken from ``self.object``, which holds the
        submitted values while a form is being saved. Only the form's fields
        count, so a view counter on the same row does not refuse a save.
        """
        obj = getattr(self, "object", None)
        if self.record_lock_mode != "exclusive" or not isinstance(obj, models.Model):
            return ""
        records = type(obj)._base_manager.using(router.db_for_write(type(obj), instance=obj))
        if for_update:
            records = records.select_for_update()
        record = records.filter(pk=obj.pk).first()
        if record is None:
            return "deleted"
        get_form_class = getattr(self, "get_form_class", None)
        form_class = get_form_class() if callable(get_form_class) else None
        names = list(form_class.base_fields) if form_class is not None else None
        values = []
        for name, value in sorted(model_to_dict(record, fields=names).items()):
            if isinstance(value, list):  # many-to-many
                value = sorted(str(getattr(item, "pk", item)) for item in value)
            values.append((name, str(value)))
        return hashlib.sha256(repr(values).encode()).hexdigest()

    def _reload_record_form(self) -> None:
        """Fill the form from the stored record again, dropping what was typed."""
        version = self._stored_form_version()
        if version != "deleted":
            self.object.refresh_from_db()  # type: ignore[attr-defined]  # mixin: the form view provides it
            reset = getattr(self, "reset_form", None)
            if callable(reset):
                reset()
        self.record_form_version = version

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
            priority = _priority_of(record)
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
        """Refresh the cached lock snapshot, and the form when the lock reaches this editor."""
        new_state = self.get_record_lock_state()
        for editor in new_state["editors"]:
            # A restored view, or another tab that took the lock over, has this
            # user's claim on the presence record only.
            if editor["is_self"] and editor["lock_priority"] > self._record_lock_priority:
                self._record_lock_priority = editor["lock_priority"]
        if self.record_lock_mode == "exclusive":
            was_locked = self._record_lock_snapshot["locked_by_other"]
            if was_locked and not new_state["locked_by_other"]:
                # The previous holder may have saved since this form was filled.
                if self.record_form_version != self._stored_form_version():
                    self._reload_record_form()
                self._record_lock_unclaimed_form = dict(getattr(self, "form_data", None) or {})
            elif new_state["locked_by_other"]:
                self._record_lock_unclaimed_form = None
            elif (
                self._record_lock_unclaimed_form is not None
                and self._record_lock_unclaimed_form != getattr(self, "form_data", None)
            ):
                self._claim_lock(new_state["editors"])
                self._store_own_presence_meta()
                new_state = self.get_record_lock_state()
        if new_state != self._record_lock_snapshot:
            self._record_lock_snapshot = new_state
            self._record_lock_revision += 1
        return new_state

    def _store_own_presence_meta(self) -> bool:
        if (
            not self._presence_tracked
            or not self._presence_user_id
            or not self._presence_connection_id
        ):
            return False
        presence_key = self._tracked_presence_key()
        meta = self.get_editor_meta()
        self._presence_meta = meta
        PresenceManager.join_connection(
            presence_key, self._presence_user_id, self._presence_connection_id, meta
        )
        return True

    def _update_own_presence_meta(self) -> None:
        """Persist updated editor metadata (lock claim / focused field) and notify peers."""
        if self._store_own_presence_meta():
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
        if self.record_lock_mode != "exclusive" or current["is_lock_holder"]:
            return
        self._claim_lock(current["editors"])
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
        """Guard saves in ``exclusive`` mode.

        Refused when another editor holds the lock, and when the stored record is
        not the one the form was filled from, so that a form opened before someone
        else's save cannot overwrite it. The form then shows the stored values.
        """
        if self.record_lock_mode == "exclusive":
            state = self.get_record_lock_state()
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
            obj = self.object  # type: ignore[attr-defined]  # mixin: the form view provides it
            with transaction.atomic(using=router.db_for_write(type(obj), instance=obj)):
                # The row stays locked until the save is done (where the database can).
                unchanged = self.record_form_version == self._stored_form_version(for_update=True)
                if unchanged:
                    result = super().form_valid(form)  # type: ignore[misc]
            if unchanged:
                self.record_form_version = self._stored_form_version()
                return result
            self._reload_record_form()
            self.error_message = (
                "Not saved: this record was deleted after you opened it."
                if self.record_form_version == "deleted"
                else "Not saved: this record changed after you opened it. "
                "The form now shows the latest version."
            )
            return None
        return super().form_valid(form)  # type: ignore[misc]

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        # First: it may fill the form from the stored record again.
        lock_state = self._refresh_record_lock_state()
        context = super().get_context_data(**kwargs)
        provide_context(self, context, RECORD_LOCK_PROVIDER.name, "record_lock", lock_state)
        return context


__all__ = [
    "RECORD_LOCK_PROVIDER",
    "RecordLockMixin",
    "format_editors_message",
]
