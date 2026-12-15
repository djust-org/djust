"""Preflight checks for routed views with explicit state (#4427, #4428)."""

import sys

from django.core.checks import Error, Warning
from django.urls import path

from djust import LiveView, state
from django.contrib.auth.middleware import AuthenticationMiddleware

from djust.checks import components

SESSION = "django.contrib.sessions.middleware.SessionMiddleware"
AUTH = "django.contrib.auth.middleware.AuthenticationMiddleware"


class BaseView(LiveView):
    abstract = True
    selection = state("", persist="server")


class InheritedView(BaseView):
    pass


class RedeclaredView(BaseView):
    selection = state("", persist="server", render=False)
    login_required = False


class RenderOnlyView(BaseView):
    selection = state("")


def check_views(settings, monkeypatch, *views):
    monkeypatch.setattr(
        sys.modules[__name__],
        "urlpatterns",
        [path(f"{i}/", view.as_view()) for i, view in enumerate(views)],
        raising=False,
    )
    settings.ROOT_URLCONF = __name__
    return components.check_routed_exposure(None)


def test_inherited_grant_names_the_concrete_view_and_field(settings, monkeypatch):
    settings.MIDDLEWARE = [SESSION, AUTH]
    messages = check_views(settings, monkeypatch, InheritedView, InheritedView, RedeclaredView)
    assert len(messages) == 1
    error = messages[0]
    assert isinstance(error, Error)
    assert error.id == "djust.V038"
    assert "InheritedView" in error.msg and "selection" in error.msg
    assert "redeclare" in error.hint.lower()


def test_public_view_still_needs_a_request_user(settings, monkeypatch):
    settings.MIDDLEWARE = [SESSION]
    messages = check_views(settings, monkeypatch, RedeclaredView, RenderOnlyView)
    assert len(messages) == 1
    warning = messages[0]
    assert isinstance(warning, Warning)
    assert warning.id == "djust.C047"
    assert "RedeclaredView" in warning.msg and "RenderOnlyView" not in warning.msg
    assert "request.user" in warning.hint


def test_standard_middleware_or_no_persistence(settings, monkeypatch):
    settings.MIDDLEWARE = [SESSION, AUTH]
    assert not check_views(settings, monkeypatch, RedeclaredView)
    settings.MIDDLEWARE = [SESSION]
    assert not check_views(settings, monkeypatch, RenderOnlyView)


def test_custom_stack_can_suppress_the_warning_independently(settings, monkeypatch):
    settings.MIDDLEWARE = [SESSION, "project.auth.CustomMiddleware"]
    settings.DJUST_CONFIG = {"suppress_checks": ["C047"]}
    messages = check_views(settings, monkeypatch, InheritedView, RedeclaredView)
    assert [m.id for m in messages] == ["djust.V038"]


class ProfileAuthenticationMiddleware(AuthenticationMiddleware):
    """A project subclass: it still supplies request.user."""


def test_authentication_middleware_subclass_satisfies_the_check(settings, monkeypatch):
    settings.MIDDLEWARE = [SESSION, f"{__name__}.ProfileAuthenticationMiddleware"]
    assert not check_views(settings, monkeypatch, RedeclaredView)


def test_unimportable_middleware_is_skipped_not_raised(settings, monkeypatch):
    settings.MIDDLEWARE = [SESSION, "project.missing.Middleware"]
    messages = check_views(settings, monkeypatch, RedeclaredView)
    assert [m.id for m in messages] == ["djust.C047"]
    settings.MIDDLEWARE = [SESSION, "project.missing.Middleware", AUTH]
    assert not check_views(settings, monkeypatch, RedeclaredView)
