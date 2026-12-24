"""Background tasks a page can watch, cancel and reattach to (djust.live_tasks)."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.utils import timezone

from djust import LiveView, live_tasks
from djust.decorators import event_handler
from djust.live_tasks import (
    LiveTaskMixin,
    TaskCancelled,
    TaskFailed,
    TaskRun,
    clear_live_tasks,
    live_task,
)
from djust.models import LiveTaskRun
from djust.testing import LiveViewTestClient
from djust.tests._frames import legacy_type

from ._ws_frames import receive_until

MOD = __name__

try:
    from django.tasks import task as _task  # noqa: F401
except ImportError:
    BACKENDS = "django_tasks.backends"
else:
    BACKENDS = "django.tasks.backends"

IMMEDIATE = {"default": {"BACKEND": f"{BACKENDS}.immediate.ImmediateBackend"}}
DUMMY = {"default": {"BACKEND": f"{BACKENDS}.dummy.DummyBackend"}}

pytestmark = pytest.mark.django_db(transaction=True)

CALLS: list = []


@live_task
def export(run, count, fail=None):
    CALLS.append(count)
    for done in range(1, count + 1):
        run.progress(done, count, f"row {done}")
    if fail == "user":
        raise TaskFailed("No orders to export")
    if fail == "bug":
        raise ValueError("secret detail")
    return {"rows": count}


@live_task
async def aexport(run, count):
    await run.aprogress(count, count)
    await run.acheck_cancelled()
    return count


#: Set by a test: called by ``step`` between its two halves.
BETWEEN: list = []


@live_task
def step(run):
    CALLS.append("first")
    run.progress(1, 4, "first half")
    for call in BETWEEN:
        call(run)
    try:
        run.check_cancelled()
        CALLS.append("second")
    except Exception:  # a task's own broad except must not swallow a cancel
        CALLS.append("swallowed")
    finally:
        CALLS.append("cleaned up")
    return "both"


class ExportView(LiveTaskMixin, LiveView):
    template = (
        f'<div dj-root dj-view="{MOD}.ExportView">'
        "{% if live_tasks.export %}"
        '{% include "djust/live_task.html" with task=live_tasks.export %}'
        "[{{ live_tasks.export.status }}:{{ live_tasks.export.result.rows }}]"
        "{% endif %}"
        "{% for key, task in live_tasks.items %}({{ key }}={{ task.status }}){% endfor %}</div>"
    )

    def mount(self, request, **kwargs):
        self.finished = []

    @event_handler
    def go(self, count: int = 2):
        self.start_task(export, count)

    @event_handler
    async def ago(self, count: int = 2):
        await self.astart_task(export, count)

    def handle_task_finished(self, task):
        self.finished.append((task.key, task.status))


class OtherView(ExportView):
    pass


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    CALLS.clear()
    BETWEEN.clear()
    with override_settings(TASKS=IMMEDIATE):
        yield


@pytest.fixture
def queued_only():
    """A backend that queues and never runs: the test is the worker."""
    with override_settings(TASKS=DUMMY):
        yield


def page(path="/orders/1/", user=None, session="s1", cls=ExportView):
    view = cls()
    view.request = RequestFactory().get(path)
    view.request.user = user or AnonymousUser()
    view.request.session = SimpleNamespace(session_key=session)
    view.finished = []
    return view


def work(task, view, *args, **kwargs):
    """Run the queued task as a worker would."""
    key = task.func.__name__
    return task.call(*args, _djust_run=view.live_tasks[key].run_id, **kwargs)


def user(pk):
    return SimpleNamespace(pk=pk, is_authenticated=True)


# -- running -----------------------------------------------------------------


def test_a_task_runs_and_its_result_reaches_the_page():
    view = page()
    shown = view.start_task(export, 3)
    assert (shown.status, shown.result, shown.percent) == ("succeeded", {"rows": 3}, 100)
    assert view.finished == [("export", "succeeded")]
    assert LiveTaskRun.objects.get().result_id


def test_an_async_task_runs():
    assert page().start_task(aexport, 7).result == 7


def test_a_live_task_is_still_an_ordinary_django_task():
    assert export.enqueue(2).return_value == {"rows": 2}
    assert LiveTaskRun.objects.count() == 0


def test_using_keeps_the_task_startable(queued_only):
    assert page().start_task(export.using(priority=5), 1).status == "queued"


def test_only_a_live_task_can_be_started():
    with pytest.raises(TypeError, match="@live_task"):
        page().start_task(lambda run: None)
    with pytest.raises(TypeError, match="takes_context"):
        live_task(takes_context=True)


@pytest.mark.parametrize(
    "fail, shown", [("user", "No orders to export"), ("bug", live_tasks.GENERIC_ERROR)]
)
def test_a_failure_shows_only_text_meant_for_the_user(fail, shown):
    task = page().start_task(export, 1, fail=fail)
    assert (task.status, task.error) == ("failed", shown)


def test_the_backend_sees_the_original_exception(queued_only):
    view = page()
    view.start_task(export, 1, fail="bug")
    with pytest.raises(ValueError, match="secret detail"):
        work(export, view, 1, fail="bug")


def test_a_result_that_is_not_json_fails_the_task(queued_only, monkeypatch):
    view = page()
    view.start_task(step)
    monkeypatch.setattr(live_tasks.json, "dumps", _raise_type_error)
    with pytest.raises(TypeError):
        work(step, view)
    assert LiveTaskRun.objects.get().status == "failed"


def _raise_type_error(*args, **kwargs):
    raise TypeError("not JSON serializable")


def test_a_task_that_cannot_be_queued_is_recorded_as_failed_and_raises():
    view = page()
    with pytest.raises(TypeError):
        view.start_task(export, object())
    assert LiveTaskRun.objects.get().status == "failed"


def test_the_task_is_queued_when_the_transaction_commits():
    from django.db import transaction

    view = page()
    with transaction.atomic():
        assert view.start_task(export, 2).status == "queued"
        assert CALLS == []
    assert CALLS == [2]


# -- one at a time -----------------------------------------------------------


def test_starting_an_active_task_again_starts_nothing(queued_only):
    view = page()
    first = view.start_task(export, 1)
    assert page().start_task(export, 1).run_id == first.run_id


def test_keys_run_side_by_side(queued_only):
    view = page()
    view.start_task(export, 1, key="a")
    view.start_task(export, 1, key="b")
    assert list(view.live_tasks) == ["a", "b"]


def test_a_finished_task_can_be_started_again():
    view = page()
    first = view.start_task(export, 1)
    second = view.start_task(export, 2)
    assert first.run_id != second.run_id and second.result == {"rows": 2}
    assert LiveTaskRun.objects.count() == 1


# -- progress ----------------------------------------------------------------


def test_progress_is_visible_while_the_task_runs(queued_only):
    view = page()
    view.start_task(step)
    seen = []
    BETWEEN.append(lambda run: seen.append(page().live_tasks["step"]))
    work(step, view)
    assert (seen[0].status, seen[0].percent, seen[0].message) == ("running", 25, "first half")


def test_progress_writes_are_throttled_but_the_last_one_is_not(queued_only, monkeypatch):
    view = page()
    view.start_task(step)
    run = TaskRun(view.live_tasks["step"].run_id)
    assert run._begin()
    writes = []
    monkeypatch.setattr(run, "_touch", lambda fields: writes.append(dict(fields)))
    for done in range(1, 101):
        run.progress(done, 100)
    assert [w["current"] for w in writes] == [1, 100]


def test_percent_is_unknown_without_a_total(queued_only):
    view = page()
    assert view.start_task(step).percent is None


def test_a_database_hiccup_while_reporting_does_not_end_the_task(queued_only, monkeypatch):
    from django.db import OperationalError

    view = page()
    view.start_task(export, 3)

    def locked(*args, **kwargs):
        raise OperationalError("database is locked")

    monkeypatch.setattr(TaskRun, "_touch", locked)
    assert work(export, view, 3) == {"rows": 3}


# -- cancelling --------------------------------------------------------------


def test_a_queued_task_that_is_cancelled_never_runs(queued_only):
    view = page()
    view.start_task(export, 1)
    view.cancel_task("export")
    assert view.live_tasks["export"].status == "cancelled"
    work(export, view, 1)
    assert CALLS == []


def test_a_running_task_stops_where_it_reports(queued_only):
    view = page()
    view.start_task(step)

    def cancel(run):
        view.cancel_task("step")
        shown = view.live_tasks["step"]
        assert (shown.status, shown.cancelling, shown.can_cancel) == ("running", True, False)

    BETWEEN.append(cancel)
    assert work(step, view) is None
    assert CALLS == ["first", "cleaned up"]
    view._on_live_tasks_changed()
    assert view.live_tasks["step"].status == "cancelled"
    assert view.finished == [("step", "cancelled")]


def test_a_finished_task_is_not_cancelled():
    view = page()
    view.start_task(export, 1)
    view.cancel_task("export")
    assert view.live_tasks["export"].status == "succeeded"


def test_a_task_whose_worker_died_can_be_ended_and_started_again(queued_only):
    view = page()
    view.start_task(export, 1)
    old = TaskRun(view.live_tasks["export"].run_id)
    old._begin()
    LiveTaskRun.objects.update(updated_at=timezone.now() - timedelta(seconds=301))
    view._on_live_tasks_changed()
    assert view.live_tasks["export"].stalled
    view.cancel_task("export")
    assert view.live_tasks["export"].status == "cancelled"

    new = view.start_task(export, 1)
    # The old worker comes back: it is told to stop and changes nothing.
    with pytest.raises(TaskCancelled):
        old.progress(1, 1)
    old._succeed("stale")
    view._on_live_tasks_changed()
    assert view.live_tasks["export"] == new


# -- deliveries by an at-least-once backend ------------------------------------


def test_a_task_delivered_again_after_success_is_not_run_twice(queued_only):
    view = page()
    view.start_task(export, 1)
    assert work(export, view, 1) == work(export, view, 1) == {"rows": 1}
    assert CALLS == [1]


def test_a_failed_task_can_be_retried_by_its_backend(queued_only):
    view = page()
    view.start_task(export, 1)
    with pytest.raises(ValueError):
        work(export, view, 1, fail="bug")
    work(export, view, 1)
    assert LiveTaskRun.objects.get().status == "succeeded"


def test_a_worker_told_to_stop_records_the_failure(queued_only):
    view = page()
    view.start_task(step)

    def stop(run):
        raise SystemExit

    BETWEEN.append(stop)
    with pytest.raises(SystemExit):
        work(step, view)
    assert LiveTaskRun.objects.get().status == "failed"


# -- whose task it is --------------------------------------------------------


def test_a_reload_finds_the_task_again(queued_only):
    run_id = page().start_task(export, 1).run_id
    assert page().live_tasks["export"].run_id == run_id


def test_a_logged_in_user_finds_it_from_another_session(queued_only):
    page(user=user(1), session="laptop").start_task(export, 1)
    assert "export" in page(user=user(1), session="phone").live_tasks


@pytest.mark.parametrize(
    "stranger",
    [
        {"session": "s2"},
        {"user": user(1)},
        {"path": "/orders/2/"},
        {"cls": OtherView},
        {"session": None},
    ],
)
def test_nobody_else_sees_or_cancels_it(queued_only, stranger):
    page().start_task(export, 1)
    other = page(**stranger)
    assert other.live_tasks == {}
    other.cancel_task("export")
    other.dismiss_task("export")
    assert LiveTaskRun.objects.get().status == "queued"


def test_users_do_not_see_each_others_tasks(queued_only):
    page(user=user(1)).start_task(export, 1)
    assert page(user=user(2)).live_tasks == {}


def test_tenants_do_not_share_tasks(queued_only):
    class TenantPage(ExportView):
        def get_state_key_prefix(self):
            return "tenant"

    def tenant_page(tenant):
        view = page(user=user(1), cls=TenantPage)
        view._tenant = tenant
        return view

    tenant_page(SimpleNamespace(id=1)).start_task(export, 1)
    assert "export" in tenant_page(SimpleNamespace(id=1)).live_tasks
    assert tenant_page(SimpleNamespace(id=2)).live_tasks == {}
    assert tenant_page(None).live_tasks == {}
    with pytest.raises(RuntimeError, match="tenant"):
        tenant_page(None).start_task(export, 1)


def test_the_session_key_is_not_stored(queued_only):
    page(session="topsecret").start_task(export, 1)
    row = LiveTaskRun.objects.values().get()
    assert "topsecret" not in json.dumps(row, default=str)


def test_dismissing_forgets_a_finished_task_only(queued_only):
    view = page()
    view.start_task(export, 1)
    view.dismiss_task("export")
    assert "export" in view.live_tasks
    work(export, view, 1)
    view.dismiss_task("export")
    assert page().live_tasks == {}


def test_old_records_are_cleared():
    now = timezone.now()

    def row(name, status, days):
        LiveTaskRun.objects.create(
            slot=name,
            scope="s",
            key=name,
            run_id=name,
            status=status,
            created_at=now,
            updated_at=now - timedelta(days=days),
        )

    row("done-new", "succeeded", 1)
    row("done-old", "failed", 8)
    row("busy-old", "running", 8)
    row("dead", "queued", 31)
    assert clear_live_tasks() == 2
    assert set(LiveTaskRun.objects.values_list("key", flat=True)) == {"done-new", "busy-old"}
    assert clear_live_tasks(everything=True) == 1
    assert LiveTaskRun.objects.get().key == "busy-old"


# -- the template ------------------------------------------------------------


def test_the_included_template_offers_what_the_task_allows(queued_only):
    client = LiveViewTestClient(ExportView)
    client.mount()
    client.send_event("go", count=4)
    html = client.render()
    assert 'dj-click="cancel_live_task"' in html and 'dj-value-key="export"' in html
    assert "Waiting to start" in html and "value=" not in html.split("</progress>")[0]
    client.send_event("cancel_live_task", key="export")
    html = client.render()
    assert "Cancelled" in html and "<progress" not in html
    client.send_event("dismiss_live_task", key="export")
    assert "export" not in client.render()


def test_messages_are_escaped(queued_only):
    client = LiveViewTestClient(ExportView)
    client.mount()
    client.send_event("go", count=1)
    LiveTaskRun.objects.update(status="running", message="<script>x</script>")
    client.send_event("refresh_live_tasks")
    assert "<script>x" not in client.render()


# -- over a real WebSocket ---------------------------------------------------


async def _connect(session_key, url="/orders/1/"):
    from channels.testing import WebsocketCommunicator

    from djust.websocket import LiveViewConsumer

    communicator = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/")
    communicator.scope["session"] = SimpleNamespace(session_key=session_key)
    communicator.scope["user"] = AnonymousUser()
    connected, _ = await communicator.connect()
    assert connected
    await communicator.receive_json_from()
    await communicator.send_json_to({"type": "mount", "view": f"{MOD}.ExportView", "url": url})
    for _ in range(8):
        frame = await communicator.receive_json_from(timeout=30)
        if legacy_type(frame) == "mount":
            return communicator, frame
    raise AssertionError("no mount frame")


async def _until(communicator, text):
    return await receive_until(
        communicator, lambda frames: text in json.dumps(frames), what=repr(text)
    )


@pytest.fixture
def live(queued_only):
    from django.contrib.sessions.backends.db import SessionStore

    session = SessionStore()
    session.create()
    with override_settings(LIVEVIEW_ALLOWED_MODULES=[MOD]):
        yield session.session_key


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["go", "ago"])
async def test_progress_result_and_reload_over_a_websocket(live, event):
    first, _ = await _connect(live)
    second, _ = await _connect(live)  # the same user's other tab
    await first.send_json_to({"type": "event", "event": event, "params": {"count": 3}})
    await _until(first, "queued")
    await _until(second, "queued")

    run = TaskRun((await LiveTaskRun.objects.aget()).run_id)
    await sync_to_async(run._begin)()
    await sync_to_async(lambda: run.progress(1, 3, "row one"))()
    await _until(first, "row one")
    await _until(second, "row one")

    # A reload while it runs shows it at once, and keeps following it.
    await first.disconnect()
    first, mounted = await _connect(live)
    assert "row one" in json.dumps(mounted)
    await sync_to_async(lambda: run._succeed({"rows": 3}))()
    await _until(first, "succeeded")
    await _until(second, "succeeded")
    await first.disconnect()
    await second.disconnect()


async def _connect_sse(session_key, url):
    """The page's SSE stream: ``(session, mount frame)``."""
    from importlib import import_module

    from django.conf import settings

    from djust.sse import DjustSSEStreamView, _sse_sessions

    sid = str(uuid.uuid4())
    request = RequestFactory().get(
        f"/djust/sse/{sid}/", {"view": f"{MOD}.ExportView", "_djust_url": url}
    )
    request.user = AnonymousUser()
    engine = import_module(settings.SESSION_ENGINE)
    request.session = await sync_to_async(engine.SessionStore)(session_key)
    await DjustSSEStreamView().get(request, session_id=sid)
    session = _sse_sessions[sid]
    while True:
        frame = session.queue.get_nowait()
        if legacy_type(frame) == "mount":
            return session, frame


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/orders/1/", "/orders/a%20b/"])
async def test_a_task_belongs_to_the_page_not_the_connection(live, path):
    """Started over a socket: on its own page over HTTP, SSE and WebSocket, and on no other."""
    socket, _ = await _connect(live, path)
    await socket.send_json_to({"type": "event", "event": "go", "params": {}})
    await _until(socket, "queued")
    await socket.disconnect()

    assert "export" in await sync_to_async(lambda: page(path, session=live).live_tasks)()
    for url, shown in ((path, True), ("/orders/2/", False)):
        socket, mounted = await _connect(live, url)
        await socket.disconnect()
        assert ("queued" in json.dumps(mounted)) is shown
        stream, mounted = await _connect_sse(live, url)
        stream.shutdown()
        assert ("queued" in json.dumps(mounted)) is shown


@pytest.mark.django_db
def test_an_embedded_view_uses_the_pages_path():
    parent, child = page("/djust/sse/x/"), page("/djust/sse/x/message/")
    parent._djust_page_path = "/orders/1/"
    child._parent_view = parent
    assert child.get_live_task_scope() == "/orders/1/"


@pytest.mark.asyncio
async def test_the_cancel_button_reaches_the_worker(live):
    page_, _ = await _connect(live)
    await page_.send_json_to({"type": "event", "event": "go", "params": {}})
    await _until(page_, "queued")
    run = TaskRun((await LiveTaskRun.objects.aget()).run_id)
    await sync_to_async(run._begin)()
    await _until(page_, "running")
    await page_.send_json_to(
        {"type": "event", "event": "cancel_live_task", "params": {"key": "export"}}
    )
    await _until(page_, "Cancelling")
    with pytest.raises(TaskCancelled):
        await sync_to_async(lambda: run.progress(1, 2))()
    await page_.disconnect()


@pytest.mark.asyncio
async def test_a_task_that_ends_between_the_render_and_the_join_is_not_missed(live, monkeypatch):
    """The page renders, the task ends, and only then does the page join the group."""
    from djust import push

    starter, _ = await _connect(live)
    await starter.send_json_to({"type": "event", "event": "go", "params": {}})
    await _until(starter, "queued")
    await starter.disconnect()
    run = TaskRun((await LiveTaskRun.objects.aget()).run_id)
    await sync_to_async(run._begin)()

    real = push._live_task_group

    async def ends_first(view):
        await sync_to_async(lambda: run._succeed({"rows": 2}))()
        return await real(view)

    monkeypatch.setattr(push, "_live_task_group", ends_first)
    late, mounted = await _connect(live)
    assert "running" in json.dumps(mounted)
    await _until(late, "succeeded")
    await late.disconnect()
