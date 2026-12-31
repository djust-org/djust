"""Background tasks a page can watch, cancel and find again after a reload.

``start_async`` runs work inside the web process, so a deploy ends it and a
reload loses sight of it. A *live task* is a `Django task
<https://docs.djangoproject.com/en/stable/topics/tasks/>`_, run by whatever
worker the project's ``TASKS`` backend uses, plus what Django Tasks leaves out:
progress, cancelling, and a page that picks the task up again::

    # orders/tasks.py
    from djust import live_task

    @live_task
    def export(run, order_ids):
        for done, order_id in enumerate(order_ids, 1):
            write_row(order_id)
            run.progress(done, len(order_ids))
        return {"url": save_file()}

    # orders/views.py
    class OrdersView(LiveTaskMixin, LiveView):
        @event_handler
        def start_export(self):
            self.start_task(export, self.order_ids)

    # orders.html
    {% if live_tasks.export %}
      {% include "djust/live_task.html" with task=live_tasks.export %}
    {% endif %}

How it fits together: the database row (:class:`djust.models.LiveTaskRun`) is
the only source of truth. The worker writes to it and announces "something
changed" to the page's channel-layer group; the page reads the row again and
renders. A lost announcement therefore costs freshness, never correctness.

Guide: ``docs/website/guides/live-tasks.md``.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
import uuid
from dataclasses import dataclass
import datetime
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from asgiref.sync import async_to_sync, sync_to_async
from django.core.exceptions import ImproperlyConfigured

from djust._internal.exposure.core import ProviderContract
from djust._internal.exposure.diagnostics import log_failure
from djust._internal.exposure.providers import provide_context
from .decorators import event_handler, push_handler

logger = logging.getLogger(__name__)

__all__ = [
    "LiveTask",
    "LiveTaskMixin",
    "LiveTaskTrayView",
    "TaskArtifact",
    "TaskCancelled",
    "TaskFailed",
    "TaskResult",
    "TaskRun",
    "clear_live_tasks",
    "live_task",
    "prune_scope_tasks",
]

#: ``run.progress()`` writes at most this often; the calls between are free.
PROGRESS_INTERVAL_S = 0.5

GENERIC_ERROR = "Something went wrong."

_ACTIVE = ("queued", "running")
_RUN_ARG = "_djust_run"
_MAX_TEXT = 500
_MAX_KEY = 200
_RESULT_ENVELOPE_KEY = "__djust_task_result__"
_SAFE_ARTIFACT_SCHEMES = frozenset({"", "http", "https"})

#: Process-local timestamp of the last opportunistic retention prune sweep.
_last_auto_prune_at: float = 0.0


def _safe_artifact_url(url: str) -> str:
    """Validate an artifact download URL; reject unsafe schemes and protocol-relative URLs."""
    if not isinstance(url, str):
        raise ValueError("TaskArtifact url must be a string")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("TaskArtifact url must not be empty")
    if cleaned.startswith("//") or any(ord(ch) < 0x20 for ch in cleaned):
        raise ValueError("TaskArtifact url must be a safe relative or http(s) URL")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _SAFE_ARTIFACT_SCHEMES:
        raise ValueError(
            "TaskArtifact url scheme %r is not allowed; use a relative path or http(s)"
            % parsed.scheme
        )
    if parsed.scheme and not parsed.netloc:
        raise ValueError("TaskArtifact absolute url must include a host")
    return cleaned


def _format_human_size(size_bytes: Optional[int]) -> str:
    if size_bytes is None or isinstance(size_bytes, bool) or size_bytes < 0:
        return ""
    value = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return ""


@dataclass(frozen=True)
class TaskArtifact:
    """Typed downloadable output produced by a ``@live_task`` (e.g. a CSV/PDF export)."""

    url: str
    label: str = "Download"
    filename: str = ""
    content_type: str = ""
    size_bytes: Optional[int] = None
    expires_at: Optional[str] = None

    def __post_init__(self) -> None:
        safe_url = _safe_artifact_url(self.url)
        object.__setattr__(self, "url", safe_url)
        object.__setattr__(self, "label", str(self.label or "Download")[:_MAX_TEXT])
        object.__setattr__(self, "filename", str(self.filename or "")[:_MAX_KEY])
        object.__setattr__(self, "content_type", str(self.content_type or "")[:_MAX_KEY])
        if self.size_bytes is not None:
            if isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int):
                raise ValueError("TaskArtifact size_bytes must be a non-negative int or None")
            if self.size_bytes < 0:
                raise ValueError("TaskArtifact size_bytes must be non-negative")
        if self.expires_at is not None:
            if isinstance(self.expires_at, (datetime.datetime, datetime.date)):
                object.__setattr__(self, "expires_at", self.expires_at.isoformat())
            else:
                object.__setattr__(self, "expires_at", str(self.expires_at)[:_MAX_KEY])

    @property
    def human_size(self) -> str:
        return _format_human_size(self.size_bytes)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "url": self.url,
            "label": self.label,
            "filename": self.filename,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "expires_at": self.expires_at,
        }
        return payload

    def as_context(self) -> Dict[str, Any]:
        return {**self.to_dict(), "human_size": self.human_size}

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["TaskArtifact"]:
        if not isinstance(raw, dict):
            return None
        try:
            return cls(
                url=raw.get("url", ""),
                label=raw.get("label", "Download"),
                filename=raw.get("filename", ""),
                content_type=raw.get("content_type", ""),
                size_bytes=raw.get("size_bytes"),
                expires_at=raw.get("expires_at"),
            )
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class TaskResult:
    """Typed return envelope for a ``@live_task`` carrying summary, data, and artifacts."""

    summary: str = ""
    data: Any = None
    artifacts: Tuple[TaskArtifact, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", str(self.summary or "")[:_MAX_TEXT])
        if isinstance(self.artifacts, TaskArtifact):
            items: Tuple[TaskArtifact, ...] = (self.artifacts,)
        else:
            items = tuple(self.artifacts)
        for item in items:
            if not isinstance(item, TaskArtifact):
                raise TypeError("TaskResult artifacts must be TaskArtifact instances")
        object.__setattr__(self, "artifacts", items)

    def to_dict(self) -> Dict[str, Any]:
        return {
            _RESULT_ENVELOPE_KEY: 1,
            "summary": self.summary,
            "data": self.data,
            "artifacts": [a.to_dict() for a in self.artifacts],
        }


def _encode_task_result(result: Any, extra_artifacts: List[TaskArtifact]) -> Any:
    """Normalize a task's return value (plus ``run.add_artifact()`` outputs) to JSON."""
    if isinstance(result, TaskResult):
        combined = (*extra_artifacts, *result.artifacts)
        envelope = TaskResult(summary=result.summary, data=result.data, artifacts=combined)
        return json.loads(json.dumps(envelope.to_dict()))
    if isinstance(result, TaskArtifact):
        combined = (*extra_artifacts, result)
        envelope = TaskResult(summary="", data=result.to_dict(), artifacts=combined)
        return json.loads(json.dumps(envelope.to_dict()))
    if extra_artifacts:
        envelope = TaskResult(summary="", data=result, artifacts=tuple(extra_artifacts))
        return json.loads(json.dumps(envelope.to_dict()))
    return json.loads(json.dumps(result))


def _decode_task_result(stored: Any) -> Tuple[Any, str, Tuple[TaskArtifact, ...]]:
    """Decode ``LiveTaskRun.result`` into ``(result_data, summary, artifacts)``."""
    if isinstance(stored, dict) and stored.get(_RESULT_ENVELOPE_KEY) == 1:
        summary = str(stored.get("summary") or "")
        data = stored.get("data")
        raw_artifacts = stored.get("artifacts")
        artifacts: List[TaskArtifact] = []
        if isinstance(raw_artifacts, list):
            for entry in raw_artifacts:
                parsed = TaskArtifact.from_dict(entry)
                if parsed is not None:
                    artifacts.append(parsed)
        return data, summary, tuple(artifacts)
    return stored, "", ()


class TaskCancelled(BaseException):
    """Raised inside a live task by ``run.progress()`` once it was cancelled.

    Not an ``Exception``, so a task's own ``except Exception`` does not keep it
    running (as with ``asyncio.CancelledError``). Let it propagate; use
    ``try/finally`` to clean up.
    """


class TaskFailed(Exception):
    """Raise from a live task to fail with a message the user may read.

    Any other exception shows a generic message, because its text may carry
    internals; the original still reaches the task backend and its log.
    """


# ---------------------------------------------------------------------------
# The worker's side
# ---------------------------------------------------------------------------


def _rows() -> Any:
    from .models import LiveTaskRun

    return LiveTaskRun.objects


def _db() -> str:
    from django.db import router

    from .models import LiveTaskRun

    return router.db_for_write(LiveTaskRun)


def _now() -> datetime.datetime:
    from django.utils import timezone

    return timezone.now()


def _group_name(scope: str) -> str:
    return f"djust_tasks_{scope[:40]}"


def _announce(scope: str) -> None:
    """Tell the open pages of ``scope`` to read their tasks again, after commit."""
    from django.db import transaction

    transaction.on_commit(lambda: _send_changed(scope), using=_db())


def _send_changed(scope: str) -> None:
    from channels.layers import get_channel_layer

    from .push import live_tasks_changed_message

    try:
        layer = get_channel_layer()
        if layer is not None:
            group = _group_name(scope)
            async_to_sync(layer.group_send)(group, live_tasks_changed_message(group))
    except Exception as exc:  # noqa: BLE001 - the row is right; only freshness is lost
        log_failure(logger, exc, "Could not announce a live task change: %s", exc, level="warning")


class TaskRun:
    """The first argument of a live task: how it reports back to the page.

    When the task was enqueued without a page (``export.enqueue(...)``), every
    method does nothing.
    """

    def __init__(self, run_id: Optional[str] = None, scope: str = "") -> None:
        #: Unique per ``start_task`` call, and the same on a retry: usable as
        #: an idempotency key.
        self.id = run_id
        self._scope = scope
        self._fields: Dict[str, Any] = {}
        self._artifacts: List[TaskArtifact] = []
        self._written = 0.0

    def add_artifact(
        self,
        url: str,
        *,
        label: str = "Download",
        filename: str = "",
        content_type: str = "",
        size_bytes: Optional[int] = None,
        expires_at: Optional[str] = None,
    ) -> TaskArtifact:
        """Attach a downloadable artifact (e.g. an export file link) to this task run."""
        artifact = TaskArtifact(
            url=url,
            label=label,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            expires_at=expires_at,
        )
        self._artifacts.append(artifact)
        return artifact

    async def aadd_artifact(
        self,
        url: str,
        *,
        label: str = "Download",
        filename: str = "",
        content_type: str = "",
        size_bytes: Optional[int] = None,
        expires_at: Optional[str] = None,
    ) -> TaskArtifact:
        """:meth:`add_artifact` for an ``async def`` task."""
        return self.add_artifact(
            url,
            label=label,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            expires_at=expires_at,
        )

    def progress(
        self,
        current: Optional[int] = None,
        total: Optional[int] = None,
        message: Optional[str] = None,
    ) -> None:
        """Report progress, and stop here if the task was cancelled.

        Call it as often as you like: it writes at most every half second (and
        always when ``current`` reaches ``total``). Omitted arguments keep
        their last value. Raises :class:`TaskCancelled` when a write finds the
        task cancelled, dismissed or replaced.
        """
        if current is not None:
            self._fields["current"] = int(current)
        if total is not None:
            self._fields["total"] = int(total)
        if message is not None:
            self._fields["message"] = str(message)[:_MAX_TEXT]
        if self.id is None:
            return
        reached = total is not None and current is not None and current >= total
        now = time.monotonic()
        if self._written and not reached and now - self._written < PROGRESS_INTERVAL_S:
            return
        self._written = now
        from django.db import DatabaseError

        try:
            self._touch(self._fields)
        except DatabaseError as exc:
            # A missed report is not worth the work done so far.
            log_failure(
                logger, exc, "Could not record live task progress: %s", exc, level="warning"
            )

    def check_cancelled(self) -> None:
        """Raise :class:`TaskCancelled` if the task was cancelled. Always asks
        the database, so use it before a step that should not start in vain."""
        if self.id is not None:
            self._touch({}, announce=False)

    async def aprogress(
        self,
        current: Optional[int] = None,
        total: Optional[int] = None,
        message: Optional[str] = None,
    ) -> None:
        """:meth:`progress` for an ``async def`` task."""
        await sync_to_async(self.progress)(current, total, message)

    async def acheck_cancelled(self) -> None:
        """:meth:`check_cancelled` for an ``async def`` task."""
        await sync_to_async(self.check_cancelled)()

    def _touch(self, fields: Dict[str, Any], announce: bool = True) -> None:
        # One statement writes and asks: it matches no row once the run is
        # cancelled, dismissed or replaced by a newer one.
        if (
            not _rows()
            .filter(run_id=self.id, status="running", cancel_requested=False)
            .update(updated_at=_now(), **fields)
        ):
            raise TaskCancelled()
        if announce:
            _announce(self._scope)

    # -- the wrapper's half --------------------------------------------------

    def _begin(self) -> bool:
        """Claim the run. ``False``: there is nothing (left) to do."""
        # RUNNING and FAILED too: a backend may deliver a task again after its
        # worker died, or retry one that failed.
        claimed = (
            _rows()
            .filter(
                run_id=self.id,
                status__in=("queued", "running", "failed"),
                cancel_requested=False,
            )
            .update(status="running", current=0, message="", error="", updated_at=_now())
        )
        scope = _rows().filter(run_id=self.id).values_list("scope", flat=True).first()
        self._scope = scope or ""
        if claimed:
            _announce(self._scope)
            return True
        self._finish("cancelled")  # a re-delivered run whose cancel was pending
        return False

    def _stored_result(self) -> Any:
        """What a run delivered twice returns the second time."""
        return _rows().filter(run_id=self.id).values_list("result", flat=True).first()

    def _finish(self, status: str, **fields: Any) -> None:
        if (
            _rows()
            .filter(run_id=self.id, status="running")
            .update(status=status, updated_at=_now(), **fields)
        ):
            _announce(self._scope)
            _maybe_auto_prune(scope=self._scope)

    def _succeed(self, result: Any) -> Any:
        # Refuse here what the task backend would refuse after us, so the two
        # records agree. Return the JSON-safe encoded payload so Django's task
        # backend (normalize_json) can store TaskResult return values too.
        encoded = _encode_task_result(result, self._artifacts)
        self._finish("succeeded", result=encoded)
        return encoded

    def _fail(self, exc: BaseException) -> None:
        text = str(exc) if isinstance(exc, TaskFailed) else ""
        try:
            self._finish("failed", error=(text or GENERIC_ERROR)[:_MAX_TEXT])
        except Exception as error:  # noqa: BLE001 - keep the task's own exception
            log_failure(logger, error, "Could not record a live task's failure: %s", error)


def _wrap(func: Callable[..., Any]) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def arunner(*args: Any, **kwargs: Any) -> Any:
            run = TaskRun(kwargs.pop(_RUN_ARG, None))
            if run.id is None:
                return await func(run, *args, **kwargs)
            if not await sync_to_async(run._begin)():
                return await sync_to_async(run._stored_result)()
            try:
                result = await func(run, *args, **kwargs)
                return await sync_to_async(run._succeed)(result)
            except TaskCancelled:
                await sync_to_async(run._finish)("cancelled")
                return None
            except BaseException as exc:
                await sync_to_async(run._fail)(exc)
                raise

        return arunner

    @wraps(func)
    def runner(*args: Any, **kwargs: Any) -> Any:
        run = TaskRun(kwargs.pop(_RUN_ARG, None))
        if run.id is None:
            return func(run, *args, **kwargs)
        if not run._begin():
            return run._stored_result()
        try:
            result = func(run, *args, **kwargs)
            return run._succeed(result)
        except TaskCancelled:
            run._finish("cancelled")
            return None
        except BaseException as exc:
            # BaseException: a worker told to stop mid-task (SystemExit).
            run._fail(exc)
            raise

    return runner


def _django_task() -> Callable[..., Any]:
    """Django's ``task`` decorator, or its backport's before Django 6.0."""
    try:
        from django.tasks import task
    except ImportError:
        try:
            from django_tasks import task
        except ImportError:
            raise ImproperlyConfigured(
                "@live_task needs Django 6.0 or later, or the django-tasks package "
                "(pip install django-tasks) on an earlier Django."
            ) from None
    return task  # type: ignore[no-any-return]


def live_task(function: Optional[Callable[..., Any]] = None, **options: Any) -> Any:
    """Declare a Django task that a page can start with ``self.start_task()``.

    The function, sync or async, must be at module level and takes a
    :class:`TaskRun` first. Arguments and the return value must be JSON
    serializable. ``options`` are those of Django's ``@task`` (``priority``,
    ``queue_name``, ``backend``). The result is an ordinary Django task:
    ``.using()`` and ``.enqueue()`` work as documented there.
    """
    if options.get("takes_context"):
        raise TypeError("live_task does not support takes_context: the first argument is the run")

    def decorate(func: Callable[..., Any]) -> Any:
        runner = _wrap(func)
        runner._djust_live_task = True  # type: ignore[attr-defined]
        return _django_task()(**options)(runner)

    return decorate(function) if function is not None else decorate


# ---------------------------------------------------------------------------
# The page's side
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveTask:
    """One background task as the page sees it: a snapshot, not a handle."""

    key: str
    run_id: str
    #: ``queued``, ``running``, ``succeeded``, ``failed`` or ``cancelled``.
    status: str
    current: int
    total: Optional[int]
    message: str
    #: What the task returned, once it succeeded.
    result: Any
    #: Text for the user, once it failed.
    error: str
    #: Cancelling was asked for and the task has not stopped yet.
    cancelling: bool
    #: Running, but silent for longer than ``live_task_stall_after``.
    stalled: bool
    #: Optional human-readable completion summary from :class:`TaskResult`.
    summary: str = ""
    #: Typed downloadable artifacts attached to this task.
    artifacts: Tuple[TaskArtifact, ...] = ()

    @property
    def active(self) -> bool:
        return self.status in _ACTIVE

    @property
    def percent(self) -> Optional[int]:
        """0 to 100, or ``None`` while the total is unknown."""
        if self.status == "succeeded":
            return 100
        if not self.total or self.total < 0:
            return None
        return max(0, min(100, self.current * 100 // self.total))

    @property
    def can_cancel(self) -> bool:
        return self.active and (self.stalled or not self.cancelling)

    def as_context(self) -> Dict[str, Any]:
        """The plain values a template renders."""
        return {
            "key": self.key,
            "label": self.key.replace("_", " "),
            "status": self.status,
            "active": self.active,
            "current": self.current,
            "total": self.total,
            "percent": self.percent,
            "message": self.message,
            "result": self.result,
            "summary": self.summary,
            "artifacts": [a.as_context() for a in self.artifacts],
            "error": self.error,
            "cancelling": self.cancelling,
            "stalled": self.stalled,
            "can_cancel": self.can_cancel,
        }


LIVE_TASKS_PROVIDER = ProviderContract("djust.live_tasks", rendered=frozenset({"live_tasks"}))


def _digest(*parts: str) -> str:
    """64 hex characters naming ``parts``; keyed, so a stored digest does not
    let anyone test guesses at a session key."""
    from django.utils.crypto import salted_hmac

    return salted_hmac("djust.live_tasks", json.dumps(parts), algorithm="sha256").hexdigest()


class LiveTaskMixin:
    """Lets a LiveView start background tasks and show them as they run.

    List it before ``LiveView``. Templates get ``live_tasks``, a dict of
    :meth:`LiveTask.as_context` by key. Put the mixin on the page's view: an
    embedded child view receives no pushes, so it would show its tasks only
    when it renders for another reason.

    A task belongs to the view, the page's path and the user (the session, for
    an anonymous visitor): nobody else can see or cancel it, and the same user
    finds it again on reload or in a second tab. Override
    :meth:`get_live_task_scope` to share it between paths.
    """

    _djust_live_tasks = True
    _djust_context_providers = (LIVE_TASKS_PROVIDER,)

    #: Seconds without a sign of life after which a running task counts as
    #: stalled (its worker probably died) and cancelling ends it at once.
    live_task_stall_after: float = 300

    #: Optional shared namespace for cross-view / sticky-tray visibility.
    #: When set (e.g. ``"global"``), every view sharing this value sees the
    #: same user- and tenant-scoped tasks across ``live_redirect`` navigation.
    live_task_scope: Optional[str] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        from djust._internal.exposure.providers import require_mixin_before_view

        require_mixin_before_view(cls, LiveTaskMixin)

    # -- starting and cancelling ----------------------------------------------

    def start_task(
        self, task: Any, *args: Any, key: Optional[str] = None, **kwargs: Any
    ) -> LiveTask:
        """Queue ``task`` (a :func:`live_task`) and show it as ``live_tasks.<key>``.

        ``key`` defaults to the function's name; name it to run several side by
        side (``key="export-5"``). While a task with that key is still active
        it is returned and nothing is started, so a double click is harmless.
        The rest is passed to the task. It is queued when the surrounding
        transaction commits.
        """
        from django.db import transaction

        from djust._internal.transport.surviving_work import refuse_if_disposed

        refuse_if_disposed(self, "start a task")
        if not getattr(getattr(task, "func", None), "_djust_live_task", False):
            raise TypeError("start_task() needs a function declared with @live_task")
        key = task.func.__name__ if key is None else key
        if not isinstance(key, str) or not 0 < len(key) <= _MAX_KEY:
            raise ValueError("key must be a string of 1 to %d characters" % _MAX_KEY)
        scope = self._live_task_scope(starting=True)
        assert scope is not None  # starting=True raises instead

        run_id = uuid.uuid4().hex
        if self._claim_slot(scope, key, run_id):

            def enqueue() -> None:
                try:
                    queued = task.enqueue(*args, **kwargs, **{_RUN_ARG: run_id})
                except Exception:
                    _rows().filter(run_id=run_id, status="queued").update(
                        status="failed", error=GENERIC_ERROR, updated_at=_now()
                    )
                    raise
                _rows().filter(run_id=run_id).update(result_id=str(queued.id)[:200])

            # Read it before the queue sees it: a backend that runs the task
            # right here then finishes it as a worker would.
            self._load_live_tasks()
            transaction.on_commit(enqueue, using=_db())
            _announce(scope)
            _maybe_auto_prune(scope=scope)
        self._load_live_tasks()
        return self.live_tasks[key]

    @staticmethod
    def _claim_slot(scope: str, key: str, run_id: str) -> bool:
        """Record a new run, unless the key has an active one."""
        from django.db import IntegrityError, transaction

        now = _now()
        fresh: Dict[str, Any] = {
            "run_id": run_id,
            "result_id": "",
            "status": "queued",
            "cancel_requested": False,
            "current": 0,
            "total": None,
            "message": "",
            "result": None,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        slot = _digest(scope, key)
        if (
            _rows()
            .filter(slot=slot, status__in=("succeeded", "failed", "cancelled"))
            .update(**fresh)
        ):
            return True
        try:
            with transaction.atomic(using=_db()):
                _rows().create(slot=slot, scope=scope, key=key, **fresh)
        except IntegrityError:
            return False  # active, or another tab was first
        return True

    async def astart_task(
        self, task: Any, *args: Any, key: Optional[str] = None, **kwargs: Any
    ) -> LiveTask:
        """:meth:`start_task` for an ``async def`` handler."""
        from .sync_turn import sync_step

        started: LiveTask = await sync_to_async(sync_step(self, "hook", self.start_task))(
            task, *args, key=key, **kwargs
        )
        return started

    def cancel_task(self, key: str) -> None:
        """Cancel the task ``key`` of this page; a finished or unknown one is left alone.

        A queued task never runs. A running one stops at its next
        ``run.progress()``: nothing can interrupt it between two calls.
        """
        scope = self._live_task_scope()
        if scope is None:
            return
        row = _rows().filter(slot=_digest(scope, key))
        now = _now()
        silent = now - datetime.timedelta(seconds=self.live_task_stall_after)
        changed = (
            row.filter(status="queued").update(status="cancelled", updated_at=now)
            # Its worker is gone: nobody is left to answer a request.
            or row.filter(status="running", updated_at__lt=silent).update(
                status="cancelled", updated_at=now
            )
            or row.filter(status="running").update(cancel_requested=True)
        )
        if changed:
            _announce(scope)
        self._load_live_tasks()

    async def acancel_task(self, key: str) -> None:
        """:meth:`cancel_task` for an ``async def`` handler."""
        from .sync_turn import sync_step

        await sync_to_async(sync_step(self, "hook", self.cancel_task))(key)

    def dismiss_task(self, key: str) -> None:
        """Forget a finished task, so it is not shown again after a reload."""
        scope = self._live_task_scope()
        if scope is None:
            return
        if _rows().filter(slot=_digest(scope, key)).exclude(status__in=_ACTIVE).delete()[0]:
            _announce(scope)
        self._load_live_tasks()

    def dismiss_all_finished_tasks(self) -> int:
        """Forget every finished task in this view's scope; active tasks remain."""
        scope = self._live_task_scope()
        if scope is None:
            return 0
        removed = int(_rows().filter(scope=scope).exclude(status__in=_ACTIVE).delete()[0])
        if removed:
            _announce(scope)
        self._load_live_tasks()
        return removed

    # -- what the page shows --------------------------------------------------

    @property
    def live_tasks(self) -> Dict[str, LiveTask]:
        """This page's tasks by key, the oldest first."""
        if "_live_task_snapshots" not in self.__dict__:
            self._load_live_tasks()
        snapshots: Dict[str, LiveTask] = self.__dict__["_live_task_snapshots"]
        return snapshots

    def handle_task_finished(self, task: LiveTask) -> None:
        """Called once when a task this open page was showing as active ends.

        For one-off effects such as a flash message. What the page must show
        belongs in the template, from ``live_tasks``: this is not called for a
        task that ended while no page was open.
        """

    def get_live_task_scope(self) -> str:
        """What, besides the view and the user, a task belongs to: the path the page was opened at.

        A ``live_patch`` to another path does not change it. Return a constant to find the same tasks on every path of the view.
        """
        # A live mount records the page's path on the page view, where an
        # embedded view finds it too. An event's request can have another path.
        view: Any = self
        while view is not None:
            path = vars(view).get("_djust_page_path")
            if path:
                return str(path)
            view = getattr(view, "_parent_view", None)
        return str(getattr(getattr(self, "request", None), "path", ""))

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        context: Dict[str, Any] = super().get_context_data(**kwargs)  # type: ignore[misc]
        tasks = {key: task.as_context() for key, task in self.live_tasks.items()}
        provide_context(self, context, LIVE_TASKS_PROVIDER.name, "live_tasks", tasks)
        return context

    # -- events ---------------------------------------------------------------

    @event_handler
    def cancel_live_task(self, key: str = "") -> None:
        """What the Cancel button of ``djust/live_task.html`` calls."""
        self.cancel_task(key)

    @event_handler
    def dismiss_live_task(self, key: str = "") -> None:
        """What the Dismiss button of ``djust/live_task.html`` calls."""
        self.dismiss_task(key)

    @event_handler
    def dismiss_finished_tasks(self) -> None:
        """What the Clear finished button of ``djust/live_task_tray.html`` calls."""
        self.dismiss_all_finished_tasks()

    @event_handler
    def refresh_live_tasks(self) -> None:
        """Read the tasks again: a ``dj-poll`` target for pages without a live
        connection, or without a channel layer their workers share."""
        if not self._load_live_tasks():
            self._skip_render = True

    @push_handler
    def _on_live_tasks_changed(self) -> None:
        if not self._load_live_tasks():
            self._skip_render = True

    # -- internals ------------------------------------------------------------

    def _load_live_tasks(self) -> bool:
        """Read this page's tasks; return whether anything changed."""
        before: Optional[Dict[str, LiveTask]] = self.__dict__.get("_live_task_snapshots")
        scope = self._live_task_scope()
        silent = _now() - datetime.timedelta(seconds=self.live_task_stall_after)
        after: Dict[str, LiveTask] = {}
        if scope is not None:
            for row in _rows().filter(scope=scope).order_by("created_at", "key"):
                result_data, summary, artifacts = _decode_task_result(row.result)
                after[row.key] = LiveTask(
                    key=row.key,
                    run_id=row.run_id,
                    status=row.status,
                    current=row.current,
                    total=row.total,
                    message=row.message,
                    result=result_data,
                    error=row.error,
                    cancelling=row.cancel_requested and row.status in _ACTIVE,
                    stalled=row.status == "running" and row.updated_at < silent,
                    summary=summary,
                    artifacts=artifacts,
                )
        self._live_task_snapshots = after
        for key, task in after.items():
            old = (before or {}).get(key)
            if old and old.active and not task.active and old.run_id == task.run_id:
                self.handle_task_finished(task)
        return after != before

    def _has_active_live_tasks(self) -> bool:
        snapshots = self.__dict__.get("_live_task_snapshots") or {}
        return any(task.active for task in snapshots.values())

    def _live_task_group(self) -> Optional[str]:
        """The channel-layer group of this page's tasks. Called after every
        turn: the scope is remembered, so only the first call computes it."""
        scope = self._live_task_scope()
        return None if scope is None else _group_name(scope)

    def _live_task_scope(self, starting: bool = False) -> Optional[str]:
        """The digest naming whose tasks these are; ``None`` when nobody's."""
        known: Optional[str] = self.__dict__.get("_live_task_scope_id")
        if known is not None:
            return known
        from .push import view_tenant_scope

        tenant = view_tenant_scope(self)
        if tenant is None:
            if starting:
                raise RuntimeError("start_task() needs a resolved tenant on a tenant view")
            return None
        request = getattr(self, "request", None)
        user = getattr(request, "user", None)
        session_key = getattr(getattr(request, "session", None), "session_key", None)
        if user is not None and user.is_authenticated:
            owner = ("user", str(user.pk))
        elif session_key:
            owner = ("session", str(session_key))
        elif starting:
            logger.warning(
                "%s started a task for a visitor without a session: "
                "it cannot be found again after a reload",
                type(self).__name__,
            )
            owner = ("view", uuid.uuid4().hex)
        else:
            return None
        shared = getattr(self, "live_task_scope", None)
        if isinstance(shared, str) and shared:
            scope = _digest("shared", shared, tenant, *owner)
        else:
            cls = type(self)
            scope = _digest(
                f"{cls.__module__}.{cls.__qualname__}",
                tenant,
                str(self.get_live_task_scope()),
                *owner,
            )
        self._live_task_scope_id = scope
        return scope


def _retention_setting(name: str, default: Any) -> Any:
    try:
        from .config import config

        return config.get(name, default)
    except Exception:  # noqa: BLE001 - safe fallback before Django settings load
        return default


def prune_scope_tasks(scope: str, max_finished: int) -> int:
    """Keep at most ``max_finished`` most-recently-updated finished rows for ``scope``."""
    if not scope or isinstance(max_finished, bool) or max_finished < 0:
        return 0
    finished_slots = list(
        _rows()
        .filter(scope=scope)
        .exclude(status__in=_ACTIVE)
        .order_by("-updated_at", "-created_at")
        .values_list("slot", flat=True)[max_finished:]
    )
    if not finished_slots:
        return 0
    return int(_rows().filter(slot__in=finished_slots).delete()[0])


def clear_live_tasks(
    *,
    everything: bool = False,
    retention_days: Optional[float] = None,
    stale_active_days: Optional[float] = None,
) -> int:
    """Delete expired records of background tasks (``djust clear`` / auto-prune).

    Defaults come from ``DJUST_CONFIG["live_task_retention_days"]`` (7 days)
    and ``DJUST_CONFIG["live_task_stale_active_days"]`` (30 days). Setting a
    retention value to ``None`` disables age-based pruning for that bucket.
    ``everything=True`` deletes every finished row immediately and leaves active
    rows alone.
    """
    now = _now()
    finished = _rows().exclude(status__in=_ACTIVE)
    if everything:
        return int(finished.delete()[0])

    if retention_days is None:
        retention_days = _retention_setting("live_task_retention_days", 7)
    if stale_active_days is None:
        stale_active_days = _retention_setting("live_task_stale_active_days", 30)

    removed = 0
    if retention_days is not None and not isinstance(retention_days, bool) and retention_days >= 0:
        cutoff = now - datetime.timedelta(days=float(retention_days))
        removed += int(finished.filter(updated_at__lt=cutoff).delete()[0])
    if (
        stale_active_days is not None
        and not isinstance(stale_active_days, bool)
        and stale_active_days >= 0
    ):
        dead_cutoff = now - datetime.timedelta(days=float(stale_active_days))
        removed += int(_rows().filter(status__in=_ACTIVE, updated_at__lt=dead_cutoff).delete()[0])
    return removed


def _maybe_auto_prune(scope: Optional[str] = None, *, force: bool = False) -> int:
    """Best-effort throttled retention pruning run during task lifecycle hooks."""
    global _last_auto_prune_at
    if not force and not _retention_setting("live_task_auto_prune", True):
        return 0
    from django.db import DatabaseError

    removed = 0
    try:
        max_per_scope = _retention_setting("live_task_max_per_scope", None)
        if scope and isinstance(max_per_scope, int) and not isinstance(max_per_scope, bool):
            removed += prune_scope_tasks(scope, max_per_scope)

        interval = _retention_setting("live_task_prune_interval", 3600)
        now_mono = time.monotonic()
        if (
            force
            or not _last_auto_prune_at
            or not isinstance(interval, (int, float))
            or interval <= 0
            or now_mono - _last_auto_prune_at >= float(interval)
        ):
            _last_auto_prune_at = now_mono
            removed += clear_live_tasks()
    except DatabaseError as exc:
        log_failure(logger, exc, "Could not auto-prune live tasks: %s", exc, level="warning")
    return removed


LIVE_TASK_TRAY_PROVIDER = ProviderContract(
    "djust.live_task_tray",
    rendered=frozenset({"has_live_tasks", "active_task_count", "finished_task_count"}),
)

from .live_view import StickyLiveView  # noqa: E402


class LiveTaskTrayView(LiveTaskMixin, StickyLiveView):
    """Sticky global background-task tray preserved across ``live_redirect`` navigation.

    Embed once in your shared base layout with::

        {% live_render "djust.live_tasks.LiveTaskTrayView" sticky=True %}

    Any page view that also sets ``live_task_scope = "global"`` (or subclasses
    this tray with a shared ``live_task_scope``) publishes tasks into the tray.
    Each task remains isolated per authenticated user (or session) and tenant.
    Subclass and set ``login_required = True`` when your tray should require
    authentication.
    """

    exposure_policy = "explicit"
    login_required = False
    sticky_id = "djust-live-task-tray"
    live_task_scope = "global"
    template_name = "djust/live_task_tray.html"
    _djust_context_providers = (LIVE_TASK_TRAY_PROVIDER,)

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        context = super().get_context_data(**kwargs)
        tasks = self.live_tasks
        active = sum(1 for task in tasks.values() if task.active)
        finished = len(tasks) - active
        provide_context(self, context, LIVE_TASK_TRAY_PROVIDER.name, "has_live_tasks", bool(tasks))
        provide_context(self, context, LIVE_TASK_TRAY_PROVIDER.name, "active_task_count", active)
        provide_context(
            self, context, LIVE_TASK_TRAY_PROVIDER.name, "finished_task_count", finished
        )
        return context
