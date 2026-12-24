"""DjustTemplateBackend: the view's context wins over the request's, as in Django.

The backend applied the context processors on top of the view's context, so a
``DetailView(model=User)`` page showed the logged-in user instead of the requested one.
"""

from __future__ import annotations

import re

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import constants, get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.middleware.csrf import get_token
from django.template import RequestContext, engines
from django.template.backends.django import DjangoTemplates
from django.test import RequestFactory, override_settings
from django.utils.safestring import mark_safe
from django.views.generic import DetailView

from djust.template.backend import DjustTemplateBackend

PROCESSORS = [
    "django.template.context_processors.request",
    "django.contrib.auth.context_processors.auth",
    "django.contrib.messages.context_processors.messages",
    __name__ + ".first",
    __name__ + ".second",
]


def first(request):
    return {"site": "first", "only_first": "one"}


def second(request):
    return {"site": "second"}


def _engine(cls, tmp_path=None):
    return cls(
        {
            "NAME": "precedence",
            "DIRS": [str(tmp_path)] if tmp_path else [],
            "APP_DIRS": False,
            "OPTIONS": {"context_processors": PROCESSORS},
        }
    )


@pytest.fixture(params=[DjangoTemplates, DjustTemplateBackend], ids=["django", "djust"])
def backend(request, tmp_path):
    """Each case runs on both engines: Django's is the rule, djust's must match it."""
    return _engine(request.param, tmp_path)


@pytest.fixture
def req(db):
    request = RequestFactory().get("/")
    request.user = get_user_model().objects.create_user("bob", password="pw")
    request.session = SessionStore()
    request._messages = FallbackStorage(request)
    return request


def test_the_views_context_wins_over_every_processor(backend, req):
    template = backend.from_string(
        "{{ user.username }}|{{ messages }}|{{ perms }}|{{ request }}|{{ site }}|{{ none }}"
    )
    own = {
        "user": get_user_model()(username="alice"),
        "messages": "mine",
        "perms": "p",
        "request": "r",
        "site": None,
    }
    assert template.render(own, req) == "alice|mine|p|r|None|"


def test_the_processors_supply_what_the_view_does_not(backend, req):
    get_messages(req).add(constants.INFO, "Saved")
    template = backend.from_string(
        "{{ user.username }}|{% for m in messages %}{{ m }}{% endfor %}|{{ request.path }}"
        "|{{ site }}|{{ only_first }}|{{ x }}"
    )
    assert template.render({"x": 1}, req) == "bob|Saved|/|second|one|1"
    assert template.render(None, req) == "bob|Saved|/|second|one|"


def test_the_csrf_token_still_renders_and_a_views_own_wins(backend, req):
    token = get_token(req)
    template = backend.from_string("{% csrf_token %}|{{ csrf_token }}")
    field, shown = template.render({"x": 1}, req).split("|")
    masked = re.search(r'<input type="hidden" name="csrfmiddlewaretoken" value="(\w+)">', field)
    assert masked and len(masked[1]) == len(token) == len(shown)
    assert backend.from_string("{{ csrf_token }}").render({"csrf_token": "own"}, req) == "own"


def test_a_views_own_csrf_input_is_escaped_unless_it_is_safe(req):
    """djust also supplies ``csrf_input``, whose markup is its own and safe; a view's is not."""
    template = _engine(DjustTemplateBackend).from_string("{{ csrf_input }}")
    assert template.render({}, req).startswith('<input type="hidden"')
    assert template.render({"csrf_input": "<b>"}, req) == "&lt;b&gt;"
    assert template.render({"csrf_input": mark_safe("<b>")}, req) == "<b>"
    assert template.render({"csrf_input": "<b>"}) == "&lt;b&gt;"


def test_a_request_context_follows_the_same_rule(req):
    backend = _engine(DjustTemplateBackend)
    context = RequestContext(req, {"user": get_user_model()(username="alice")})
    template = backend.from_string("{{ user.username }} {{ site }}")
    assert template.render(context) == "alice second"


@pytest.mark.parametrize("engine", ["DjangoTemplates", "DjustTemplateBackend"])
def test_a_user_detail_page_shows_the_requested_user(req, tmp_path, engine):
    (tmp_path / "profile.html").write_text("{{ user.username }} {{ object.username }}")
    path = {
        "DjangoTemplates": "django.template.backends.django.DjangoTemplates",
        "DjustTemplateBackend": "djust.template.backend.DjustTemplateBackend",
    }[engine]
    settings = {
        "BACKEND": path,
        "DIRS": [str(tmp_path)],
        "APP_DIRS": False,
        "OPTIONS": {"context_processors": PROCESSORS},
    }
    alice = get_user_model().objects.create_user("alice", password="pw")
    view = DetailView.as_view(model=get_user_model(), template_name="profile.html")
    with override_settings(TEMPLATES=[settings]):
        assert engines.all()[0].__class__.__name__ == engine
        page = view(req, pk=alice.pk)
        assert page.render().content.decode() == "alice alice"
