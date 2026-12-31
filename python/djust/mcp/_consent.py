"""Consent envelopes, hierarchical scopes, and audit trail for MCP Apps (#4529).

Implements the ADR-002 / ADR-005 consent model for AI-driven actions inside
an open MCP App LiveView:

* **Declarative opt-in**: only handlers decorated with :func:`agent_action` (or
  explicitly named in ``add_live_view(..., agent_actions=[...])``) may be
  invoked by the LLM.
* **Hierarchical scopes** (ADR-005):
  ``read`` < ``highlight`` < ``scroll`` < ``fill`` < ``click`` < ``full``.
* **Explicit, bounded, revocable grants**: every :class:`ConsentEnvelope` is
  bound to one connection and one authenticated subject user, carries an
  absolute expiry and operation cap, and can be revoked instantaneously from
  the iframe UI.  Destructive actions require per-call confirmation unless the
  user explicitly granted ``full`` scope.
* **Append-only audit trail**: every request, grant, denial, execution, and
  revocation emits an immutable :class:`AuditEntry`.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple, TypeVar

#: ADR-005 hierarchical scope vocabulary, from least to most privileged.
SCOPES: Tuple[str, ...] = ("read", "highlight", "scroll", "fill", "click", "full")
SCOPE_RANK: Dict[str, int] = {name: idx for idx, name in enumerate(SCOPES)}

#: Default duration (seconds) for a session-level consent grant (5 minutes).
DEFAULT_ENVELOPE_DURATION_S = 300.0
#: Default hard cap on operations per session-level consent grant.
DEFAULT_ENVELOPE_MAX_OPS = 50
#: How long an unanswered consent prompt remains valid before expiring.
CONSENT_REQUEST_TTL_S = 120.0
#: Maximum entries kept in each app's in-memory audit ring buffer.
MAX_AUDIT_ENTRIES = 500

F = TypeVar("F", bound=Callable[..., Any])


def scope_allows(granted: str, required: str) -> bool:
    """Return ``True`` iff ``granted`` scope is at least as strong as ``required``."""
    g_rank = SCOPE_RANK.get(granted)
    r_rank = SCOPE_RANK.get(required)
    if g_rank is None or r_rank is None:
        return False
    return g_rank >= r_rank


@dataclass(frozen=True)
class AgentActionMeta:
    """Metadata attached to a handler by :func:`agent_action`."""

    scope: str = "click"
    destructive: bool = False
    description: str = ""


def agent_action(
    func: Optional[F] = None,
    *,
    scope: str = "click",
    destructive: bool = False,
    description: str = "",
) -> Any:
    """Mark a LiveView ``@event_handler`` as callable by an MCP AI agent (ADR-002 / ADR-005).

    Can be stacked above or below ``@event_handler``::

        @agent_action(scope="click", description="Apply a status filter.")
        @event_handler()
        def filter_status(self, status: str = "open"):
            self.status = status

        @agent_action(scope="click", destructive=True, description="Delete an order.")
        @event_handler()
        def delete_order(self, order_id: int):
            ...

    Args:
        scope: Minimum ADR-005 consent scope required (``read``, ``highlight``,
            ``scroll``, ``fill``, ``click``, ``full``). Defaults to ``"click"``.
        destructive: When ``True``, requires per-call user confirmation even
            inside a ``click``-scoped envelope (only ``full`` skips per-call prompts).
        description: Human- and model-readable description of what the action does.
    """
    if scope not in SCOPE_RANK:
        raise ValueError("scope must be one of %s, got %r" % (", ".join(SCOPES), scope))

    def decorator(fn: F) -> F:
        meta = AgentActionMeta(
            scope=scope,
            destructive=bool(destructive),
            description=description or (fn.__doc__ or "").strip().splitlines()[0]
            if (description or fn.__doc__)
            else "",
        )
        setattr(fn, "_djust_agent_action", meta)
        return fn

    if func is not None:
        return decorator(func)
    return decorator


@dataclass
class ConsentEnvelope:
    """One bounded, revocable grant of agent-control authority (ADR-005)."""

    envelope_id: str
    connection_id: str
    subject_user_id: Any
    scope: str
    granted_at: float
    expires_at: float
    max_ops: Optional[int] = DEFAULT_ENVELOPE_MAX_OPS
    ops_executed: int = 0
    reason: str = ""
    view_path: str = ""
    revoked: bool = False
    revoked_at: Optional[float] = None
    revoked_by: Optional[str] = None

    def is_active(self, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else now
        if self.revoked:
            return False
        if ts >= self.expires_at:
            self.revoked = True
            self.revoked_at = ts
            self.revoked_by = "timeout"
            return False
        if self.max_ops is not None and self.ops_executed >= self.max_ops:
            self.revoked = True
            self.revoked_at = ts
            self.revoked_by = "ops_cap"
            return False
        return True

    def allows(
        self,
        required_scope: str,
        *,
        destructive: bool = False,
        now: Optional[float] = None,
    ) -> bool:
        if not self.is_active(now=now):
            return False
        if not scope_allows(self.scope, required_scope):
            return False
        if destructive and self.scope != "full":
            return False
        return True

    def record_op(self, now: Optional[float] = None) -> None:
        self.ops_executed += 1
        if self.max_ops is not None and self.ops_executed >= self.max_ops:
            self.revoked = True
            self.revoked_at = time.time() if now is None else now
            self.revoked_by = "ops_cap"

    def revoke(self, by: str = "subject", now: Optional[float] = None) -> None:
        if not self.revoked:
            self.revoked = True
            self.revoked_at = time.time() if now is None else now
            self.revoked_by = by

    def to_dict(self) -> Dict[str, Any]:
        return {
            "envelope_id": self.envelope_id,
            "connection_id": self.connection_id,
            "subject_user_id": self.subject_user_id,
            "scope": self.scope,
            "granted_at": self.granted_at,
            "expires_at": self.expires_at,
            "max_ops": self.max_ops,
            "ops_executed": self.ops_executed,
            "reason": self.reason,
            "view_path": self.view_path,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "revoked_by": self.revoked_by,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ConsentEnvelope":
        return cls(
            envelope_id=str(data["envelope_id"]),
            connection_id=str(data["connection_id"]),
            subject_user_id=data.get("subject_user_id"),
            scope=str(data["scope"]),
            granted_at=float(data["granted_at"]),
            expires_at=float(data["expires_at"]),
            max_ops=data.get("max_ops"),
            ops_executed=int(data.get("ops_executed", 0)),
            reason=str(data.get("reason", "")),
            view_path=str(data.get("view_path", "")),
            revoked=bool(data.get("revoked", False)),
            revoked_at=data.get("revoked_at"),
            revoked_by=data.get("revoked_by"),
        )


@dataclass
class ConsentRequest:
    """An in-flight confirmation prompt waiting for the iframe user's decision."""

    request_id: str
    connection_id: str
    subject_user_id: Any
    action: str
    scope: str
    destructive: bool
    params: Dict[str, Any]
    reason: str
    created_at: float
    expires_at: float
    event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    decision: Optional[str] = None
    envelope: Optional[ConsentEnvelope] = None
    result_text: Optional[str] = None

    def is_expired(self, now: Optional[float] = None) -> bool:
        return (time.time() if now is None else now) >= self.expires_at

    def to_prompt_payload(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "action": self.action,
            "scope": self.scope,
            "destructive": self.destructive,
            "params": self.params,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AuditEntry:
    """One immutable record in an MCP App's consent audit trail."""

    timestamp: float
    envelope_id: Optional[str]
    connection_id: str
    subject_user_id: Any
    action: str
    scope: str
    destructive: bool
    outcome: str
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "envelope_id": self.envelope_id,
            "connection_id": self.connection_id,
            "subject_user_id": self.subject_user_id,
            "action": self.action,
            "scope": self.scope,
            "destructive": self.destructive,
            "outcome": self.outcome,
            "reason": self.reason,
        }


class ConsentManager:
    """Per-app manager for ADR-005 envelopes, pending prompts, and audit entries."""

    def __init__(self, view_path: str) -> None:
        self.view_path = view_path
        self._envelopes: Dict[str, ConsentEnvelope] = {}  # connection_id -> active envelope
        self._pending: Dict[str, ConsentRequest] = {}  # request_id -> pending request
        self._audit: Deque[AuditEntry] = deque(maxlen=MAX_AUDIT_ENTRIES)

    def record(
        self,
        *,
        envelope_id: Optional[str],
        connection_id: str,
        subject_user_id: Any,
        action: str,
        scope: str,
        destructive: bool,
        outcome: str,
        reason: str = "",
    ) -> AuditEntry:
        entry = AuditEntry(
            timestamp=time.time(),
            envelope_id=envelope_id,
            connection_id=connection_id,
            subject_user_id=subject_user_id,
            action=action,
            scope=scope,
            destructive=destructive,
            outcome=outcome,
            reason=reason,
        )
        self._audit.append(entry)
        return entry

    def audit_log(self) -> List[Dict[str, Any]]:
        return [entry.to_dict() for entry in self._audit]

    def active_envelope(self, connection_id: str) -> Optional[ConsentEnvelope]:
        env = self._envelopes.get(connection_id)
        if env is None:
            return None
        if not env.is_active():
            self._envelopes.pop(connection_id, None)
            self.record(
                envelope_id=env.envelope_id,
                connection_id=connection_id,
                subject_user_id=env.subject_user_id,
                action="",
                scope=env.scope,
                destructive=False,
                outcome=env.revoked_by or "expired",
                reason=env.reason,
            )
            return None
        return env

    def restore_envelope(self, envelope: ConsentEnvelope) -> None:
        if envelope.is_active():
            self._envelopes[envelope.connection_id] = envelope

    def grant_envelope(
        self,
        connection_id: str,
        subject_user_id: Any,
        scope: str,
        *,
        duration_s: float = DEFAULT_ENVELOPE_DURATION_S,
        max_ops: Optional[int] = DEFAULT_ENVELOPE_MAX_OPS,
        reason: str = "",
    ) -> ConsentEnvelope:
        if scope not in SCOPE_RANK:
            raise ValueError("invalid consent scope %r" % (scope,))
        now = time.time()
        bounded_duration = max(1.0, min(float(duration_s), 3600.0))
        bounded_ops = None if max_ops is None else max(1, min(int(max_ops), 1000))
        env = ConsentEnvelope(
            envelope_id="env_" + secrets.token_urlsafe(12),
            connection_id=connection_id,
            subject_user_id=subject_user_id,
            scope=scope,
            granted_at=now,
            expires_at=now + bounded_duration,
            max_ops=bounded_ops,
            reason=reason,
            view_path=self.view_path,
        )
        self._envelopes[connection_id] = env
        self.record(
            envelope_id=env.envelope_id,
            connection_id=connection_id,
            subject_user_id=subject_user_id,
            action="*",
            scope=scope,
            destructive=scope == "full",
            outcome="granted_session",
            reason=reason,
        )
        return env

    def create_request(
        self,
        *,
        connection_id: str,
        subject_user_id: Any,
        action: str,
        scope: str,
        destructive: bool,
        params: Dict[str, Any],
        reason: str = "",
    ) -> ConsentRequest:
        self._prune_pending()
        now = time.time()
        req = ConsentRequest(
            request_id="req_" + secrets.token_urlsafe(12),
            connection_id=connection_id,
            subject_user_id=subject_user_id,
            action=action,
            scope=scope,
            destructive=destructive,
            params=dict(params),
            reason=reason,
            created_at=now,
            expires_at=now + CONSENT_REQUEST_TTL_S,
        )
        self._pending[req.request_id] = req
        self.record(
            envelope_id=None,
            connection_id=connection_id,
            subject_user_id=subject_user_id,
            action=action,
            scope=scope,
            destructive=destructive,
            outcome="consent_requested",
            reason=reason,
        )
        return req

    def get_request(self, request_id: str) -> Optional[ConsentRequest]:
        req = self._pending.get(request_id)
        if req is not None and req.is_expired():
            self._pending.pop(request_id, None)
            req.decision = "expired"
            req.event.set()
            return None
        return req

    def pop_request(self, request_id: str) -> Optional[ConsentRequest]:
        req = self._pending.pop(request_id, None)
        if req is not None and req.is_expired():
            req.decision = "expired"
            req.event.set()
            return None
        return req

    def revoke(
        self,
        connection_id: str,
        *,
        by: str = "subject",
    ) -> Optional[ConsentEnvelope]:
        env = self._envelopes.pop(connection_id, None)
        if env is not None:
            env.revoke(by=by)
            self.record(
                envelope_id=env.envelope_id,
                connection_id=connection_id,
                subject_user_id=env.subject_user_id,
                action="*",
                scope=env.scope,
                destructive=False,
                outcome="revoked",
                reason="revoked by %s" % by,
            )
        # Also deny any pending requests for this connection
        for req_id, req in list(self._pending.items()):
            if req.connection_id == connection_id:
                self._pending.pop(req_id, None)
                req.decision = "denied"
                req.event.set()
        return env

    def drop_connection(self, connection_id: str) -> None:
        self._envelopes.pop(connection_id, None)
        for req_id, req in list(self._pending.items()):
            if req.connection_id == connection_id:
                self._pending.pop(req_id, None)
                req.decision = "denied"
                req.event.set()

    def _prune_pending(self) -> None:
        now = time.time()
        for req_id, req in list(self._pending.items()):
            if req.is_expired(now):
                self._pending.pop(req_id, None)
                req.decision = "expired"
                req.event.set()
