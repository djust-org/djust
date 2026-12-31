"""#4398: a page load writes the session row once, not twice.

The page GET saves its state (``save_server_state`` → ``save_merged``), which
leaves the session flagged ``modified``; Django's ``SessionMiddleware`` then
saved the whole session again at the response. The response's save is now a
no-op when nothing changed since djust's save, while the cookie is still sent.
"""

from __future__ import annotations

from importlib import import_module

import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext

from djust import LiveView
from djust._internal.state.session_merge import skip_unchanged_response_save, track_session
from djust.decorators import state

pytestmark = pytest.mark.django_db(transaction=True)

DB = "django.contrib.sessions.backends.db"
_MOD = __name__


class _PageView(LiveView):
    template = "<div dj-root><p>{{ count }}</p></div>"
    count = state(0)
    #: Set by a test: a session write the view makes after djust's save.
    late_write = None

    def mount(self, request, **kwargs):
        self.count = 1

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.late_write is not None:
            self.request.session[self.late_write[0]] = self.late_write[1]
        return context


def _session_updates(queries):
    return [
        q["sql"]
        for q in queries
        if "django_session" in q["sql"] and q["sql"].lstrip().upper().startswith("UPDATE")
    ]


def _get(view_cls, cookie_key=None):
    """One GET through ``SessionMiddleware``: request, view, response."""
    from django.conf import settings

    request = RequestFactory().get("/page/")
    if cookie_key is not None:
        request.COOKIES[settings.SESSION_COOKIE_NAME] = cookie_key
    middleware = SessionMiddleware(lambda r: HttpResponse())
    middleware.process_request(request)
    from django.contrib.auth.models import AnonymousUser

    request.user = AnonymousUser()
    with CaptureQueriesContext(connection) as queries:
        response = view_cls.as_view()(request)
        response = middleware.process_response(request, response)
    return request, response, queries


def _returning_visitor():
    store = import_module(DB).SessionStore()
    store["seen"] = True
    store.create()
    return store.session_key


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_returning_visitor_page_load_writes_the_session_once():
    key = _returning_visitor()
    request, response, queries = _get(_PageView, cookie_key=key)
    assert response.status_code == 200
    assert len(_session_updates(queries.captured_queries)) == 1
    # The cookie is still sent (and renewed): the session stays "modified".
    from django.conf import settings

    assert settings.SESSION_COOKIE_NAME in response.cookies
    stored = import_module(DB).SessionStore(key).load()
    assert stored["seen"] is True


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_a_write_after_djusts_save_still_reaches_the_store():
    class LateWriteView(_PageView):
        late_write = ("cart", "full")

    key = _returning_visitor()
    _get(LateWriteView, cookie_key=key)
    stored = import_module(DB).SessionStore(key).load()
    assert stored["cart"] == "full"


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_new_visitor_gets_the_session_cookie():
    from django.conf import settings

    request, response, _ = _get(_PageView)
    assert response.status_code == 200
    cookie = response.cookies[settings.SESSION_COOKIE_NAME].value
    assert cookie == request.session.session_key
    assert import_module(DB).SessionStore(cookie).exists(cookie)


@override_settings(SESSION_ENGINE=DB)
def test_shim_is_one_shot_and_defers_to_a_cycled_key():
    store = import_module(DB).SessionStore()
    store["a"] = 1
    store.create()
    assert track_session(store)
    skip_unchanged_response_save(store)
    assert "save" in vars(store)
    old = store.session_key
    store.cycle_key()  # a login: a new key, which the backend's own save writes
    assert "save" not in vars(store)
    assert store.session_key != old
    assert import_module(DB).SessionStore(store.session_key).load()["a"] == 1


@override_settings(SESSION_ENGINE=DB)
def test_shim_with_no_change_writes_nothing():
    store = import_module(DB).SessionStore()
    store["a"] = 1
    store.create()
    assert track_session(store)
    skip_unchanged_response_save(store)
    with CaptureQueriesContext(connection) as queries:
        store.save()
    assert queries.captured_queries == []
    assert "save" not in vars(store)
    # Later saves are the backend's own again.
    with CaptureQueriesContext(connection) as queries:
        store.save()
    assert _session_updates(queries.captured_queries)


def test_untracked_session_is_left_alone():
    class Plain:
        session_key = "k"

    plain = Plain()
    skip_unchanged_response_save(plain)
    assert "save" not in vars(plain)
