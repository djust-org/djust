"""
``PostgresNotifyListener`` — process-wide async LISTEN consumer that
bridges PostgreSQL pg_notify events into Django Channels group messages.

Architecture:

* One listener per Django process. Lazy-started on the first call to
  ``ensure_listening(channel)`` (typically triggered by a view's
  ``self.listen()`` in ``mount``).
* The listener runs in a dedicated asyncio task on a **separate** psycopg
  ``AsyncConnection`` — not Django's connection pool. Long-lived LISTEN
  connections don't play nice with pgbouncer transaction pooling.
* Each NOTIFY is forwarded to ``channel_layer.group_send(
  f"djust_db_notify_{channel}", {"type": "db_notify", ...})``. The
  ``LiveViewConsumer.db_notify`` handler re-renders affected views.
* Connection drops are handled by reconnecting after a 1-second backoff
  and re-issuing LISTEN for every subscribed channel. Notifications
  missed during the drop window are lost — callers recover via the
  normal ``mount()`` re-fetch on WS reconnect. This limitation is
  documented in ``docs/website/guides/database-notifications.md``.
* **Event-loop binding (issue #808).** ``_ensure_task_started`` captures
  the running loop on the first call to ``ensure_listening()``. All
  subsequent coroutine calls that touch ``self._conn`` (``_listen_on``,
  the ``_run`` iterator, cancellation from ``areset_for_tests``) MUST
  execute on that same loop — psycopg's ``AsyncConnection`` is not
  safe to share across loops. If a second loop calls
  ``ensure_listening()`` (e.g. from ``async_to_sync`` running in a
  worker thread with its own event loop), the call is rejected with a
  ``RuntimeError`` rather than silently racing against the listener
  loop. Practical consequence: the singleton should be used from the
  ASGI worker's main event loop — which is the common path —
  ``self.listen(channel)`` from a LiveView's ``mount()`` is the
  supported entry point.
"""

import asyncio
import json
import logging
import os
import re
import threading
import uuid
from typing import Any, ClassVar, Dict, Iterable, Optional, Set, Union

from django.conf import settings

from .decorators import _validate_channel
from .exceptions import DatabaseNotificationNotSupported

logger = logging.getLogger(__name__)

# psycopg is imported lazily so the module stays importable on hosts
# without the driver. ``_import_psycopg`` raises ``DatabaseNotificationNotSupported``
# with a clear message if the dependency (or sql helpers) aren't available.
_psycopg = None
_psycopg_sql = None


def _import_psycopg() -> tuple[Any, Any]:
    global _psycopg, _psycopg_sql
    if _psycopg is not None:
        return _psycopg, _psycopg_sql
    try:
        import psycopg  # type: ignore[import-not-found]
        from psycopg import sql as _sql  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - exercised via mocks
        raise DatabaseNotificationNotSupported(
            "psycopg (>=3.2) is required for djust.db notifications. "
            "Install it via `pip install 'psycopg[binary]>=3.2'`."
        ) from exc
    _psycopg = psycopg
    _psycopg_sql = _sql
    return psycopg, _sql


# libpq connection parameters that are safe to forward from the
# DJUST_NOTIFY_DATABASE_URL query string. This is an explicit ALLOWLIST —
# anything not listed (e.g. a second ``dbname``/``user``/``password``, or an
# arbitrary param) is silently dropped so a query string cannot override the
# URL-derived credentials or smuggle an unexpected connection target. ``host``
# is allowed but special-cased below: it REPLACES the URL netloc host (the
# unix-socket use case, ``?host=/var/run/postgresql``).
_DSN_QUERY_ALLOWLIST = frozenset(
    {
        "sslmode",
        "sslrootcert",
        "sslcert",
        "sslkey",
        "host",
        "application_name",
        "connect_timeout",
    }
)


def _dsn_from_url(url: str) -> str:
    """Parse a ``DATABASE_URL``-style string into a libpq DSN string.

    Accepts the standard ``postgres://user:pass@host:port/dbname`` form
    (and the ``postgresql://`` alias, plus driver-qualified schemes like
    ``postgresql+psycopg://``). Returns the same space-separated
    ``key=value`` DSN shape that :func:`_build_dsn` produces from
    ``DATABASES['default']`` so the override path and the fallback path
    are byte-compatible.

    The engine check still applies: a non-postgresql URL scheme raises
    :class:`~djust.db.exceptions.DatabaseNotificationNotSupported`.

    **Query-string passthrough (issue #1696).** A known-safe allowlist of
    libpq connection parameters in the URL query string is appended to the
    DSN: ``sslmode``, ``sslrootcert``, ``sslcert``, ``sslkey``, ``host``,
    ``application_name``, ``connect_timeout``. This supports the common
    direct-to-Postgres LISTEN needs ``?sslmode=require`` and the unix-socket
    form ``?host=/var/run/postgresql``. Query values are percent-decoded
    consistently with the userinfo fields. Unknown query keys are silently
    ignored — a query string can never override the URL-derived
    credentials (``user``/``password``/``dbname`` are not in the allowlist).

    **``host`` precedence.** When ``?host=`` is present it REPLACES the URL
    netloc host (so the output has exactly one ``host`` key). This is the
    deterministic unix-socket behavior: ``postgres://u:p@placeholder/db?
    host=/var/run/postgresql`` routes to the socket and the netloc host is
    treated as an ignored placeholder.

    Credential safety: the URL may embed a password. This function never
    logs the URL or the resulting DSN — the value flows only into
    ``psycopg.AsyncConnection.connect``.
    """
    from urllib.parse import parse_qsl, unquote, urlparse

    parsed = urlparse(url)
    # Normalize driver-qualified schemes (``postgresql+psycopg`` etc.) to
    # the bare backend name before the engine check.
    scheme = parsed.scheme.split("+", 1)[0].lower()
    if scheme not in ("postgres", "postgresql"):
        raise DatabaseNotificationNotSupported(
            "djust.db notifications require a postgresql backend "
            f"(got DJUST_NOTIFY_DATABASE_URL scheme {scheme!r})."
        )
    # Filter the query string to the known-safe allowlist, percent-decoding
    # values the same way the userinfo fields are decoded. ``parse_qsl`` does
    # not unquote by default (keep_blank_values is irrelevant here).
    query_items = {}
    for key, val in parse_qsl(parsed.query, keep_blank_values=False):
        if key in _DSN_QUERY_ALLOWLIST:
            query_items[key] = unquote(val)
    # A ``host`` query item overrides the URL netloc host (unix-socket case)
    # so the output carries exactly one ``host`` key.
    host_val = query_items.pop("host", None) or parsed.hostname
    # ``path`` is ``/dbname`` — strip the leading slash. userinfo and host
    # are percent-decoded so passwords containing ``@`` / ``:`` round-trip.
    parts = []
    url_fields: tuple[tuple[str, object], ...] = (
        ("host", host_val),
        ("port", parsed.port),
        ("dbname", parsed.path.lstrip("/")),
        ("user", unquote(parsed.username) if parsed.username else None),
        ("password", unquote(parsed.password) if parsed.password else None),
    )
    for dsn_key, dsn_val in url_fields:
        if dsn_val:
            parts.append(f"{dsn_key}={_dsn_quote(str(dsn_val))}")
    # Append the remaining allowlisted query params after the core fields,
    # in a stable (sorted) order so the DSN is deterministic. libpq DSN values
    # containing whitespace or a quote must be single-quoted with backslash
    # escaping (application_name="djust listener" is the realistic case).
    for key in sorted(query_items):
        parts.append(f"{key}={_dsn_quote(query_items[key])}")
    return " ".join(parts)


def _dsn_quote(value: str) -> str:
    """Quote a libpq DSN value if it contains whitespace or a quote.

    libpq keyword/value DSN syntax: a value with no special characters is
    written bare; a value containing whitespace, ``'`` or ``\\`` is wrapped in
    single quotes with ``\\`` and ``'`` backslash-escaped. Bare values stay
    byte-identical so the common ``sslmode=require`` case is unchanged.
    """
    if value and not any(c.isspace() or c in "'\\" for c in value):
        return value
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _build_dsn() -> str:
    """Derive a psycopg DSN for the dedicated LISTEN connection.

    We avoid inheriting Django's connection (which may be inside a
    connection pool) by creating a dedicated ``AsyncConnection``.

    Source precedence:

    1. ``settings.DJUST_NOTIFY_DATABASE_URL`` (or the environment variable
       of the same name) — an explicit ``DATABASE_URL``-style override.
       This lets operators point the long-lived LISTEN connection at a
       direct (non-pgbouncer / session-pool) endpoint so it cannot
       saturate the request-path connection pool (issue #1687,
       djustlive #380). The engine check still applies to the override.
    2. Otherwise, fall back to ``settings.DATABASES['default']`` — the
       original behavior. When the override is unset this returns a DSN
       byte-identical to prior releases.
    """
    override = getattr(settings, "DJUST_NOTIFY_DATABASE_URL", "") or os.environ.get(
        "DJUST_NOTIFY_DATABASE_URL", ""
    )
    if override:
        return _dsn_from_url(override)
    db = settings.DATABASES.get("default", {})
    engine = db.get("ENGINE", "")
    if "postgresql" not in engine:
        raise DatabaseNotificationNotSupported(
            f"djust.db notifications require a postgresql backend (got {engine!r})."
        )
    parts = []
    for key, dsn_key in (
        ("HOST", "host"),
        ("PORT", "port"),
        ("NAME", "dbname"),
        ("USER", "user"),
        ("PASSWORD", "password"),
    ):
        val = db.get(key) or os.environ.get(f"PG{dsn_key.upper()}", "")
        if val:
            parts.append(f"{dsn_key}={_dsn_quote(str(val))}")
    return " ".join(parts)


class PostgresNotifyListener:
    """Process-wide singleton async listener for pg_notify.

    Use ``instance()`` to fetch. Call ``ensure_listening(channel)`` to
    subscribe — it's safe to call many times with the same channel.
    """

    _instance: ClassVar[Optional["PostgresNotifyListener"]] = None
    _class_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self) -> None:
        self._channels: Set[str] = set()
        self._conn: Any = None
        self._task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stopping: bool = False
        self._ready_event: Optional[asyncio.Event] = None
        self._claim_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "PostgresNotifyListener":
        with cls._class_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset_for_tests(cls) -> None:
        """Discard the process-wide singleton (fire-and-forget cancel). Test-only.

        Cancels the background task but does NOT await its completion — the
        event loop may not be running in the test context (e.g. sync test
        teardown). Tests that need to await the cancellation should use
        :meth:`areset_for_tests` from an async context.
        """
        with cls._class_lock:
            inst = cls._instance
            cls._instance = None
        if inst is not None and inst._task is not None and not inst._task.done():
            inst._stopping = True
            try:
                inst._task.cancel()
            except Exception:  # noqa: BLE001
                logger.debug("reset_for_tests: task cancel raised", exc_info=True)

    @classmethod
    def reset_for_new_loop(cls) -> None:
        """Discard the singleton when its event loop has gone away.

        Issue #896: ``PostgresNotifyListener`` is bound to whichever event
        loop first called ``ensure_listening``. If that loop has since been
        closed / replaced (server restart with a fresh ASGI loop, test
        harnesses that spin up per-test loops, sticky-session LB sending the
        WS connection to a different worker thread), the singleton's
        ``_conn`` / ``_task`` are bound to a dead loop and any later
        coroutine call fails ``_assert_same_loop``.

        If the old loop is gone, dropping the reference lets the next
        ``ensure_listening`` call from the current loop create a fresh
        singleton bound to this loop. (Its framework caller, the
        ``_restore_listen_channels`` replay of the WebSocket session
        restore, was removed in 2.0.)

        Unlike :meth:`reset_for_tests`, this is idempotent and makes NO
        attempt to gracefully cancel the stale task — the old loop is
        assumed unreachable. Garbage collection reaps the old instance.
        """
        with cls._class_lock:
            cls._instance = None

    @classmethod
    async def areset_for_tests(cls) -> None:
        """Async variant of :meth:`reset_for_tests` that awaits task cancellation.

        Issue #811: sync ``reset_for_tests`` requests cancellation but doesn't
        wait for the listener loop to actually exit. Tests that assert "the
        listener is stopped" can race the not-yet-cancelled task. Use this
        async helper from an ``async def`` test fixture / teardown to ensure
        the cancellation has been fully observed before the next test runs.
        """
        with cls._class_lock:
            inst = cls._instance
            cls._instance = None
        if inst is None or inst._task is None or inst._task.done():
            return
        inst._stopping = True
        inst._task.cancel()
        try:
            await inst._task
        except asyncio.CancelledError:
            pass  # Expected — we just cancelled it.
        except Exception:  # noqa: BLE001
            logger.debug("areset_for_tests: awaited task raised", exc_info=True)

    async def ensure_listening(self, channel: str) -> None:
        """Idempotently subscribe the listener to ``channel``.

        On first call, starts the background listener task. Subsequent
        calls are cheap: they add to the channel set and issue a
        ``LISTEN`` on the active connection if one exists.

        Raises ``RuntimeError`` if called from a different event loop
        than the one that first started the listener (issue #808) —
        psycopg's ``AsyncConnection`` is not safe to share across loops,
        so a cross-loop call would race against the background task.
        """
        _validate_channel(channel)
        owner = self._claim_loop()
        if owner is not None:
            # Several event loops (djust serve --loops N, #3128): the psycopg
            # connection and the listener task live on ONE loop; a session on
            # another loop subscribes by hopping there instead of raising.
            from ..multiloop import run_on_loop

            await run_on_loop(owner, self.ensure_listening(channel))
            return
        self._assert_same_loop()
        if channel in self._channels:
            return
        self._channels.add(channel)
        await self._ensure_task_started()
        # If the connection is up right now, issue LISTEN immediately so
        # this subscription picks up notifications without waiting for
        # the next reconnect cycle.
        if self._conn is not None:
            await self._listen_on(self._conn, channel)

    def _claim_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """With several event loops, the loop to hop to, or ``None`` to go on
        here. The first loop to subscribe claims the listener, atomically, so
        two loops never start two listener tasks. With one loop (the default)
        this always returns ``None`` and #808's same-loop check applies."""
        from ..multiloop import is_multi_loop

        if not is_multi_loop():
            return None
        here = asyncio.get_running_loop()
        with self._claim_lock:
            if self._loop is None or self._loop.is_closed():
                self._loop = here
            owner = self._loop
        if owner is here or not owner.is_running():
            return None
        return owner

    def _assert_same_loop(self) -> None:
        """Reject calls from a different event loop than the listener's.

        Issue #808: the singleton binds its psycopg ``AsyncConnection``
        to whatever loop first calls ``ensure_listening``. Any later
        caller on a different loop — typically an ``async_to_sync``
        wrapper running in a worker thread that spun up its own
        loop — would race against the listener's ``_run`` coroutine.
        Fail loudly instead of silently corrupting connection state.
        """
        if self._loop is None:
            return  # Not started yet — the next call will bind a loop.
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            return  # Not in an event loop — caller can't race us.
        if current is not self._loop:
            raise RuntimeError(
                "PostgresNotifyListener singleton is bound to a different "
                "event loop than the calling coroutine. Cross-loop use of "
                "the psycopg AsyncConnection is unsafe — see issue #808. "
                "Use self.listen(channel) from the ASGI worker's main loop."
            )

    async def _ensure_task_started(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._ready_event = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._task = self._loop.create_task(self._run())

    async def _listen_on(self, conn: Any, channel: str) -> None:
        _, sql_mod = _import_psycopg()
        await conn.execute(sql_mod.SQL("LISTEN {}").format(sql_mod.Identifier(channel)))

    async def _connect(self) -> Any:
        psycopg, _ = _import_psycopg()
        dsn = _build_dsn()
        conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        return conn

    async def _run(self) -> None:
        was_connected = False
        while not self._stopping:
            try:
                conn = await self._connect()
            except DatabaseNotificationNotSupported as exc:
                # Permanent failures: missing psycopg dependency, non-postgres
                # backend, etc. Retrying every second forever doesn't help and
                # leaks asyncio Task state per attempt — see incident
                # 2026-05-05 where a 3.5-day-old deploy with psycopg2-instead-
                # of-psycopg3 accumulated 15 GiB of orphaned Task closures.
                # Log once at WARNING and exit. Re-raises happen via
                # ``ensure_listening`` callers; the singleton stays present
                # so a fixed deploy can re-trigger startup naturally.
                logger.warning(
                    "pg listener disabled (permanent failure): %s — "
                    "fix the cause and restart the process to re-enable",
                    exc,
                )
                if self._ready_event is not None:
                    # Unblock any caller awaiting the ready event so they
                    # don't hang forever on a process that won't ever listen.
                    self._ready_event.set()
                self._stopping = True
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("pg listener connect failed: %s — retrying in 1s", exc)
                await asyncio.sleep(1.0)
                continue

            self._conn = conn
            try:
                for ch in list(self._channels):
                    await self._listen_on(conn, ch)
                if was_connected:
                    from djust._internal.state import live_queries as _live_queries

                    if _live_queries.has_pg_notify_bridge():
                        _live_queries.deliver(
                            _live_queries.Change(frozenset(), unknown=True, missed=True)
                        )
                was_connected = True
                if self._ready_event is not None:
                    self._ready_event.set()
                async for notify in conn.notifies():
                    await self._dispatch(notify.channel, notify.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("pg listener lost connection: %s — reconnecting in 1s", exc)
                await asyncio.sleep(1.0)
            finally:
                self._conn = None
                try:
                    await conn.close()
                except Exception:  # noqa: BLE001
                    logger.debug("pg listener connection close failed", exc_info=True)

    async def _dispatch(self, channel: str, raw_payload: str) -> None:
        try:
            payload: Dict[str, Any] = json.loads(raw_payload)
        except (ValueError, TypeError):
            # Accept non-JSON payloads (e.g. raw SQL `NOTIFY x, 'hello'`).
            payload = {"raw": raw_payload}

        # Optional live_queries bridge (DJUST_CONFIG["live_queries_pg_notify"]):
        # delivers external/trigger/CASCADE notifications into local live views
        # even when no external Channels layer is configured.
        from djust._internal.state import live_queries as _live_queries

        if _live_queries.is_pg_notify_channel(channel):
            _live_queries.receive_pg_notify(channel, payload)

        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        if layer is None:
            logger.debug(
                "pg listener dropped NOTIFY on %s — no Channels layer configured",
                channel,
            )
            return
        await layer.group_send(
            f"djust_db_notify_{channel}",
            {
                "type": "db_notify",
                "channel": channel,
                "payload": payload,
                # One NOTIFY, whoever receives it (``_shared_render``); not given to
                # ``handle_info()``.
                "share_id": uuid.uuid4().hex,
            },
        )


_PG_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")


def _validate_pg_ident(name: str, kind: str) -> str:
    if not isinstance(name, str) or not _PG_IDENT_RE.match(name):
        raise ValueError(f"Invalid PostgreSQL {kind} identifier: {name!r}")
    return name


def pg_notify_trigger_sql(
    model_or_table: Any,
    *,
    channel: str = "djust_live_queries",
    scope_columns: Union[str, Iterable[str]] = (),
    function_name: Optional[str] = None,
    trigger_name: Optional[str] = None,
) -> str:
    """Return idempotent PostgreSQL SQL that emits ``pg_notify`` on INSERT/UPDATE/DELETE.

    Useful in a Django ``migrations.RunSQL`` step when external writers, database
    triggers, or ``ON DELETE CASCADE`` mutate rows outside Django's ORM and you
    bridge the channel with ``DJUST_CONFIG["live_queries_pg_notify"]``.

    When ``scope_columns`` is given, the JSON payload includes ``scope`` with
    ``NEW.<col>`` on INSERT, ``OLD.<col>`` on DELETE, and both ``OLD.<col>`` and
    ``NEW.<col>`` on UPDATE so moving a row between scopes refreshes both views.
    """
    _validate_channel(channel)
    table = (
        model_or_table._meta.db_table if hasattr(model_or_table, "_meta") else str(model_or_table)
    )
    _validate_pg_ident(table, "table")
    cols_in = (scope_columns,) if isinstance(scope_columns, str) else tuple(scope_columns)
    cols = tuple(_validate_pg_ident(c, "column") for c in cols_in)
    fn = _validate_pg_ident(function_name or f"djust_notify_{table}", "function")
    trg = _validate_pg_ident(trigger_name or f"djust_notify_{table}_trg", "trigger")

    if cols:
        ins_pairs = ", ".join(f"'{c}', NEW.\"{c}\"" for c in cols)
        del_pairs = ", ".join(f"'{c}', OLD.\"{c}\"" for c in cols)
        upd_pairs = ", ".join(f'\'{c}\', json_build_array(OLD."{c}", NEW."{c}")' for c in cols)
        scope_block = (
            "    IF TG_OP = 'INSERT' THEN\n"
            f"        scope_obj := json_build_object({ins_pairs});\n"
            "    ELSIF TG_OP = 'DELETE' THEN\n"
            f"        scope_obj := json_build_object({del_pairs});\n"
            "    ELSE\n"
            f"        scope_obj := json_build_object({upd_pairs});\n"
            "    END IF;\n"
            "    payload := json_build_object(\n"
            "        'table', TG_TABLE_NAME,\n"
            "        'op', TG_OP,\n"
            "        'scope', scope_obj\n"
            "    )::text;\n"
        )
        decl_block = "DECLARE\n    scope_obj json;\n    payload text;\n"
    else:
        scope_block = (
            "    payload := json_build_object(\n"
            "        'table', TG_TABLE_NAME,\n"
            "        'op', TG_OP\n"
            "    )::text;\n"
        )
        decl_block = "DECLARE\n    payload text;\n"

    return (
        f'CREATE OR REPLACE FUNCTION "{fn}"() RETURNS trigger AS $$\n'
        f"{decl_block}"
        "BEGIN\n"
        f"{scope_block}"
        f"    PERFORM pg_notify('{channel}', payload);\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;\n"
        f'DROP TRIGGER IF EXISTS "{trg}" ON "{table}";\n'
        f'CREATE TRIGGER "{trg}"\n'
        f'AFTER INSERT OR UPDATE OR DELETE ON "{table}"\n'
        f'FOR EACH ROW EXECUTE FUNCTION "{fn}"();\n'
    )
