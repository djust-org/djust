"""Multi-process MCP App connection persistence backed by ``DJUST_STATE_STORE`` (#4529).

Single-process MCP Apps hold open ``LiveViewConsumer`` instances in process
memory.  When an MCP server runs behind multiple workers (or restarts between
tool calls), this module checkpoints each connection's metadata and serialized
LiveView state into the configured :class:`~djust.state_store.ViewStateStore`
(``DJUST_STATE_STORE`` — e.g. :class:`~djust.state_store.DatabaseViewStateStore`,
:class:`~djust.state_store.SealedSessionViewStateStore`, or a Redis/custom store)
so any worker receiving a subsequent ``<name>_socket`` call for that connection
token can transparently rehydrate the exact LiveView state and continue diffing
without losing user progress.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

from ..state_store import SessionKeptStore, StateKey, ViewStateStore, configured_store

logger = logging.getLogger(__name__)

_MCP_SESSION_PREFIX = "_djust_mcp_conn_"
_STATE_SCHEMA_VERSION = 1


@dataclass
class ConnectionCheckpoint:
    """Portable state needed to rehydrate an MCP App connection on another worker."""

    connection_id: str
    session_key: str
    owner_pk: Any
    view_path: str
    url: str
    params: Dict[str, Any]
    state_values: Dict[str, Any]
    seq: int
    expires_at: float
    consent_envelope: Optional[Dict[str, Any]] = None

    def to_bytes(self) -> bytes:
        payload = {
            "v": _STATE_SCHEMA_VERSION,
            "connection_id": self.connection_id,
            "session_key": self.session_key,
            "owner_pk": self.owner_pk,
            "view_path": self.view_path,
            "url": self.url,
            "params": self.params,
            "state_values": self.state_values,
            "seq": self.seq,
            "expires_at": self.expires_at,
            "consent_envelope": self.consent_envelope,
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_bytes(cls, raw: bytes) -> Optional["ConnectionCheckpoint"]:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict) or data.get("v") != _STATE_SCHEMA_VERSION:
            return None
        try:
            expires_at = float(data["expires_at"])
        except (KeyError, TypeError, ValueError):
            return None
        if time.time() >= expires_at:
            return None
        return cls(
            connection_id=str(data["connection_id"]),
            session_key=str(data["session_key"]),
            owner_pk=data.get("owner_pk"),
            view_path=str(data["view_path"]),
            url=str(data["url"]),
            params=dict(data.get("params") or {}),
            state_values=dict(data.get("state_values") or {}),
            seq=int(data.get("seq", 0)),
            expires_at=expires_at,
            consent_envelope=data.get("consent_envelope"),
        )


def _owner_label(owner_pk: Any) -> str:
    if owner_pk is None:
        return "anonymous"
    return "user:%s:%s" % (type(owner_pk).__name__, owner_pk)


def build_state_key(app_name: str, connection_id: str, owner_pk: Any) -> StateKey:
    """Build a caller-scoped :class:`StateKey` for an MCP App connection."""
    user_id = _owner_label(owner_pk)
    binding = hashlib.sha256(
        ("%s|%s|%s" % (app_name, user_id, connection_id)).encode("utf-8")
    ).hexdigest()
    return StateKey(
        session=connection_id,
        binding=binding,
        page="mcp_app:%s" % app_name,
        tab=connection_id,
        user_id=user_id,
        tenant_id="none",
    )


def _sealed_session_key(key: StateKey) -> str:
    return _MCP_SESSION_PREFIX + key.id[:24]


def snapshot_view_state(view: Any) -> Dict[str, Any]:
    """Extract serializable state fields from a mounted ``LiveView`` instance."""
    from ..serialization import encode_state_value

    if view is None:
        return {}
    state_fields: Dict[str, Any] = {}
    public_fields: Dict[str, Any] = {}
    fw = getattr(view, "_framework_attrs", frozenset())
    for key, value in list(view.__dict__.items()):
        if key.startswith("_state_"):
            field_name = key[len("_state_") :]
            try:
                state_fields[field_name] = encode_state_value(value)
            except Exception:  # noqa: BLE001 - skip non-serializable transient attrs
                continue
        elif not key.startswith("_") and key not in fw:
            try:
                public_fields[key] = encode_state_value(value)
            except Exception:  # noqa: BLE001 - skip non-serializable objects
                continue
    return {"_state": state_fields, "public": public_fields}


def restore_view_state(view: Any, state_values: Dict[str, Any]) -> None:
    """Restore previously snapshotted state fields onto a mounted ``LiveView``."""
    from ..serialization import decode_state_roundtrip

    if view is None or not state_values:
        return
    reactive = view.__dict__.get("_reactive_state")
    for field_name, encoded in (state_values.get("_state") or {}).items():
        try:
            value = decode_state_roundtrip(encoded)
        except Exception:  # noqa: BLE001
            continue
        view.__dict__["_state_%s" % field_name] = value
        if isinstance(reactive, set):
            reactive.add(field_name)
    for name, encoded in (state_values.get("public") or {}).items():
        if name.startswith("_"):
            continue
        try:
            value = decode_state_roundtrip(encoded)
        except Exception:  # noqa: BLE001
            continue
        setattr(view, name, value)


class McpConnectionStore:
    """Persist and reload MCP App connections across server processes."""

    def __init__(self, app_name: str, explicit_store: Optional[ViewStateStore] = None) -> None:
        self.app_name = app_name
        self._explicit_store = explicit_store

    def _resolve_store(self) -> Optional[ViewStateStore]:
        if self._explicit_store is not None:
            return self._explicit_store
        return configured_store()

    @property
    def enabled(self) -> bool:
        return self._resolve_store() is not None

    def save_checkpoint(self, checkpoint: ConnectionCheckpoint) -> None:
        store = self._resolve_store()
        if store is None:
            return
        key = build_state_key(self.app_name, checkpoint.connection_id, checkpoint.owner_pk)
        raw = checkpoint.to_bytes()
        expires = int(checkpoint.expires_at)
        try:
            if isinstance(store, SessionKeptStore):
                from datetime import datetime, timezone as dt_tz

                from django.contrib.sessions.models import Session

                sealed = store.seal(key, raw)
                expire_dt = datetime.fromtimestamp(expires, tz=dt_tz.utc)
                Session.objects.update_or_create(
                    session_key=_sealed_session_key(key),
                    defaults={"session_data": sealed, "expire_date": expire_dt},
                )
            else:
                store.save(key, raw, expires=expires)
        except Exception as exc:  # noqa: BLE001 - never fail a turn if store is down
            err_name = type(exc).__name__
            logger.warning(
                "MCP App state store save failed for %s: %s",
                self.app_name,
                err_name,
            )

    def load_checkpoint(self, connection_id: str, owner_pk: Any) -> Optional[ConnectionCheckpoint]:
        store = self._resolve_store()
        if store is None:
            return None
        key = build_state_key(self.app_name, connection_id, owner_pk)
        try:
            raw: Optional[bytes]
            if isinstance(store, SessionKeptStore):
                from django.contrib.sessions.models import Session

                sealed = (
                    Session.objects.filter(session_key=_sealed_session_key(key))
                    .values_list("session_data", flat=True)
                    .first()
                )
                raw = store.open(key, sealed) if isinstance(sealed, str) else None
            else:
                raw = store.load(key)
        except Exception as exc:  # noqa: BLE001
            err_name = type(exc).__name__
            logger.warning(
                "MCP App state store load failed for %s: %s",
                self.app_name,
                err_name,
            )
            return None
        if raw is None:
            return None
        checkpoint = ConnectionCheckpoint.from_bytes(raw)
        if checkpoint is None:
            return None
        # Defense in depth: StateKey already binds owner_pk, verify payload too.
        if checkpoint.owner_pk != owner_pk or checkpoint.connection_id != connection_id:
            return None
        return checkpoint

    def delete_checkpoint(self, connection_id: str, owner_pk: Any) -> None:
        store = self._resolve_store()
        if store is None:
            return
        key = build_state_key(self.app_name, connection_id, owner_pk)
        try:
            if isinstance(store, SessionKeptStore):
                from django.contrib.sessions.models import Session

                Session.objects.filter(session_key=_sealed_session_key(key)).delete()
            else:
                store.delete([key])
        except Exception as exc:  # noqa: BLE001
            err_name = type(exc).__name__
            logger.warning(
                "MCP App state store delete failed for %s: %s",
                self.app_name,
                err_name,
            )
