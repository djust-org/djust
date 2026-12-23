"""djust's own tables.

:class:`ViewState` holds view state for
:class:`djust.state_store.DatabaseViewStateStore`: the payload bytes djust
built, under the key it built, and when they expire. Nothing in a row is read
without the index entry the session keeps for it, so a row on its own restores
nothing (see :mod:`djust.state_store`).

:class:`LiveTaskRun` holds the latest run of each background task a page
started (:mod:`djust.live_tasks`).
"""

from __future__ import annotations

from django.db import models


class ViewState(models.Model):
    """One saved view state (``DatabaseViewStateStore``)."""

    #: ``StateKey.id``: 64 hex characters, unique per session, page and tab.
    key = models.CharField(max_length=64, primary_key=True)
    payload = models.BinaryField()
    #: Unix time after which djust does not read the row back; the sweep
    #: (``djust clear``) deletes rows past it.
    expires = models.BigIntegerField(db_index=True)

    class Meta:
        app_label = "djust"
        db_table = "djust_view_state"
        verbose_name = "view state"

    def __str__(self) -> str:
        return self.key


class LiveTaskRun(models.Model):
    """The latest run of one background task of one page (:mod:`djust.live_tasks`).

    One row per slot (page, user, task key): starting the task again reuses the
    row under a new ``run_id``, so a worker still busy with the previous run
    matches no row and can change nothing.
    """

    class Status(models.TextChoices):
        QUEUED = "queued"
        RUNNING = "running"
        SUCCEEDED = "succeeded"
        FAILED = "failed"
        CANCELLED = "cancelled"

    #: HMAC of the scope and the key.
    slot = models.CharField(max_length=64, primary_key=True)
    #: HMAC of the view, the page and the user (or session) it belongs to.
    scope = models.CharField(max_length=64, db_index=True)
    key = models.CharField(max_length=200)
    #: Names this run; what the worker is given.
    run_id = models.CharField(max_length=32, unique=True)
    #: The task backend's own result id, for looking the run up there.
    result_id = models.CharField(max_length=200, blank=True, default="")
    status = models.CharField(max_length=10, default=Status.QUEUED)
    cancel_requested = models.BooleanField(default=False)
    current = models.BigIntegerField(default=0)
    total = models.BigIntegerField(null=True)
    message = models.CharField(max_length=500, blank=True, default="")
    result = models.JSONField(null=True)
    #: What the page may show. Never an exception's own text.
    error = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField(db_index=True)

    class Meta:
        app_label = "djust"
        db_table = "djust_live_task_run"
        verbose_name = "live task run"

    def __str__(self) -> str:
        return f"{self.key} ({self.status})"
