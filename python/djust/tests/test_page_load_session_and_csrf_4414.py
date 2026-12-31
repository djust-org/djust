"""#4414: a new visitor's page load stores its session in one insert, and masks
the CSRF secret once.

1. ``get()`` gave a session without a key ``create()``: a key lookup, an empty
   insert in one transaction, then the page's save updated the row in another.
   The key is now drawn up front and the session's first save is the
   ``must_create`` insert, carrying the page's data.
2. ``ensure_csrf_cookie`` called ``get_token()`` and dropped the result, and
   the render called it again: two masks, each 32 ``SystemRandom`` draws.
   :func:`djust.security.csrf.csrf_token_for` keeps the token for the request.
"""

from __future__ import annotations

import re
from importlib import import_module

import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import connection
from django.http import HttpResponse
from django.middleware import csrf as django_csrf
from django.middleware.csrf import CsrfViewMiddleware, rotate_token
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext

from djust import LiveView
from djust._internal.state import session_merge as _session_merge
from djust._internal.state.session_merge import create_on_first_save
from djust.decorators import state
from djust.security.csrf import csrf_token_for

pytestmark = pytest.mark.django_db(transaction=True)

DB = "django.contrib.sessions.backends.db"
CACHE = "django.contrib.sessions.backends.cache"
SIGNED = "django.contrib.sessions.backends.signed_cookies"
_MOD = __name__


class _PageView(LiveView):
    template = "<div dj-root><p>{{ count }}</p><form method='post'>{% csrf_token %}</form></div>"
    count = state(0)

    def mount(self, request, **kwargs):
        self.count = 7


def _session_sql(queries):
    return [q["sql"] for q in queries if "django_session" in q["sql"]]


def _get(view_cls=_PageView, cookie_key=None):
    """One GET through the session and CSRF middleware: request, view, response."""
    from django.conf import settings
    from django.contrib.auth.models import AnonymousUser

    request = RequestFactory().get("/page/")
    if cookie_key is not None:
        request.COOKIES[settings.SESSION_COOKIE_NAME] = cookie_key
    sessions = SessionMiddleware(lambda r: HttpResponse())
    csrf = CsrfViewMiddleware(lambda r: HttpResponse())
    sessions.process_request(request)
    csrf.process_request(request)
    request.user = AnonymousUser()
    with CaptureQueriesContext(connection) as queries:
        response = view_cls.as_view()(request)
        response = csrf.process_response(request, response)
        response = sessions.process_response(request, response)
    return request, response, queries


def _store(engine=DB, key=None):
    return import_module(engine).SessionStore(key)


# --- 1. the session --------------------------------------------------------------


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_a_new_visitor_page_load_stores_the_session_in_one_insert():
    from django.conf import settings

    request, response, queries = _get()
    assert response.status_code == 200
    sql = [s.lstrip().split()[0].upper() for s in _session_sql(queries.captured_queries)]
    assert sql == ["INSERT"], _session_sql(queries.captured_queries)
    key = response.cookies[settings.SESSION_COOKIE_NAME].value
    assert key == request.session.session_key
    # The one insert holds the page's state: a returning visitor reads it.
    stored = _store(key=key).load()
    assert any(name.startswith(("liveview_", "_djust")) for name in stored), stored
    _, again, _ = _get(cookie_key=key)
    assert again.status_code == 200


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_a_returning_visitor_keeps_its_session():
    store = _store()
    store["seen"] = True
    store.create()
    request, response, _ = _get(cookie_key=store.session_key)
    assert response.status_code == 200
    assert request.session.session_key == store.session_key
    assert _store(key=store.session_key).load()["seen"] is True


@pytest.mark.parametrize("engine", [DB, CACHE])
def test_the_first_save_inserts_whoever_makes_it(engine):
    with override_settings(SESSION_ENGINE=engine):
        session = _store(engine)
        session["cart"] = "full"
        create_on_first_save(session)
        key = session.session_key
        assert key and not _store(engine).exists(key)  # no row before the save
        session.save()  # SessionMiddleware's save, with djust's never made
        assert "save" not in vars(session)  # one call; later saves are the backend's
        assert _store(engine, key).load()["cart"] == "full"
        session["cart"] = "empty"
        session.save()
        assert _store(engine, key).load()["cart"] == "empty"


@override_settings(SESSION_ENGINE=DB)
def test_a_taken_key_gets_a_new_one_as_create_does(monkeypatch):
    taken = _store()
    taken["owner"] = "someone else"
    taken.create()
    monkeypatch.setattr("django.utils.crypto.get_random_string", lambda *a, **k: taken.session_key)
    session = _store()
    session["mine"] = 1
    create_on_first_save(session)
    monkeypatch.undo()
    assert session.session_key == taken.session_key
    session.save()
    assert session.session_key != taken.session_key
    assert _store(key=taken.session_key).load() == {"owner": "someone else"}
    assert _store(key=session.session_key).load()["mine"] == 1


@override_settings(SESSION_ENGINE=DB)
def test_a_cycled_key_before_the_first_save_is_stored_under_the_new_key():
    session = _store()
    create_on_first_save(session)
    reserved = session.session_key
    session["user"] = "u1"
    session.cycle_key()  # a login during the page load
    session.save()
    assert session.session_key != reserved
    assert not _store().exists(reserved)
    assert _store(key=session.session_key).load()["user"] == "u1"


@override_settings(SESSION_ENGINE=SIGNED)
def test_a_store_without_rows_is_created_as_before(monkeypatch):
    session = _store(SIGNED)
    created = []
    monkeypatch.setattr(type(session), "create", lambda self: created.append(self))
    create_on_first_save(session)
    assert created == [session] and "save" not in vars(session)


@pytest.mark.django_db
@pytest.mark.parametrize("override", ["create", "_get_new_session_key"])
def test_a_project_store_with_its_own_create_or_keys_keeps_them(override):
    """A db store subclass that draws its own keys, or does its own work in
    ``create()``, is created through its own ``create()`` as before."""
    from django.contrib.sessions.backends import db

    calls = []

    class ProjectStore(db.SessionStore):
        if override == "create":

            def create(self):
                calls.append("create")
                super().create()

        else:

            def _get_new_session_key(self):
                calls.append("key")
                return "tenant1" + super()._get_new_session_key()[7:]

    session = ProjectStore()
    create_on_first_save(session)
    assert calls, "the project's own create()/key drawing must run"
    assert "save" not in vars(session)
    if override == "_get_new_session_key":
        assert session.session_key.startswith("tenant1")


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_gate_off_create_is_what_made_the_extra_queries(monkeypatch):
    """With ``create()`` back, the same page load makes the old round trips."""
    monkeypatch.setattr(_session_merge, "create_on_first_save", lambda s: s.create())
    _, _, queries = _get()
    sql = [s.lstrip().split()[0].upper() for s in _session_sql(queries.captured_queries)]
    assert sql.count("INSERT") == 1 and "UPDATE" in sql and "SELECT" in sql


# --- 2. the CSRF token -------------------------------------------------------------


def _count_masks(monkeypatch):
    calls = []
    original = django_csrf._mask_cipher_secret

    def counted(secret):
        calls.append(secret)
        return original(secret)

    monkeypatch.setattr(django_csrf, "_mask_cipher_secret", counted)
    return calls


def _page_tokens(html):
    meta = re.findall(r'name="djust-csrf-token" content="([^"]+)"', html)
    form = re.findall(r'name="csrfmiddlewaretoken" value="([^"]+)"', html)
    return meta, form


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_a_page_load_masks_the_secret_once(monkeypatch):
    masks = _count_masks(monkeypatch)
    request, response, _ = _get()
    html = response.content.decode()
    meta, form = _page_tokens(html)
    assert len(masks) == 1, masks
    assert meta and form and set(meta) | set(form) == {meta[0]}
    # The token is valid for the secret the response's cookie carries.
    from django.conf import settings

    secret = response.cookies[settings.CSRF_COOKIE_NAME].value
    assert django_csrf._unmask_cipher_token(meta[0]) == secret


@override_settings(SESSION_ENGINE=DB, LIVEVIEW_ALLOWED_MODULES=[_MOD])
def test_gate_off_the_render_masks_again(monkeypatch):
    """Without the kept token (``get_token()`` everywhere), the page masks twice."""
    from djust.security import csrf as djust_csrf

    masks = _count_masks(monkeypatch)
    monkeypatch.setattr(djust_csrf, "_HELD_ATTR", "_djust_csrf_token_gated_off")
    monkeypatch.setattr(
        djust_csrf, "csrf_token_for", lambda request: django_csrf.get_token(request)
    )
    _get()
    assert len(masks) >= 2, masks


def test_the_kept_token_follows_a_rotated_secret():
    request = RequestFactory().get("/")
    CsrfViewMiddleware(lambda r: HttpResponse()).process_request(request)
    first = csrf_token_for(request)
    assert csrf_token_for(request) == first
    rotate_token(request)  # a login
    second = csrf_token_for(request)
    assert second != first
    assert django_csrf._unmask_cipher_token(second) == request.META["CSRF_COOKIE"]
    assert request.META["CSRF_COOKIE_NEEDS_UPDATE"] is True
