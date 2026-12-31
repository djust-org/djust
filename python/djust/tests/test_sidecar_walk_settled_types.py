"""The sidecar walk settles a value by its exact type, and asks no questions of a floor proxy.

``_protect_sidecar_walk`` runs after every path segment the template engine resolves. It used to put a
model's floor proxy through a dozen ``isinstance`` probes, each of which read the proxy's
``__class__`` through its Python-level ``__getattribute__``: about 11,000 reads per render of a
200-row, four-column table. These tests hold both halves: the shortcut is taken, and it lets nothing
past the floor.
"""

from __future__ import annotations

import pytest
from django import forms
from django.contrib.auth.models import User
from django.db import models

from djust import serialization as S
from djust.config import get_config


@pytest.fixture
def sensitive_types():
    cfg = get_config()
    before = cfg.get("sensitive_field_types", None)
    yield lambda value: cfg.set("sensitive_field_types", value)
    cfg.set("sensitive_field_types", before)


def _count_class_reads(monkeypatch, cls):
    reads = []
    original = cls.__getattribute__

    def counting(self, name):
        if name == "__class__":
            reads.append(name)
        return original(self, name)

    monkeypatch.setattr(cls, "__getattribute__", counting)
    return reads


@pytest.mark.parametrize(
    "make",
    [
        lambda: S._SidecarModelProxy(User(username="a")),
        lambda: S._SidecarQuerySetProxy(User.objects.all()),
    ],
    ids=["model", "queryset"],
)
def test_a_floor_proxy_is_settled_without_being_asked(monkeypatch, make):
    proxy = make()
    reads = _count_class_reads(monkeypatch, type(proxy))
    assert S._protect_sidecar_walk(proxy) is proxy
    assert reads == []


def test_every_settled_type_is_one_the_long_way_returns_unchanged(monkeypatch):
    """The set is a shortcut, never a decision: with it emptied, each value gets the same answer."""

    class PlainForm(forms.Form):
        pin = forms.CharField(widget=forms.PasswordInput)

    form = S._protect_sidecar_walk(PlainForm())
    formset = S._protect_sidecar_walk(forms.formset_factory(PlainForm)())
    samples = [
        S._FloorSafeText("<b>x</b>"),
        S._FlooredCall(len),
        S._FlooredObject(object()),
        S._SidecarModelProxy(User(username="a")),
        S._SidecarQuerySetProxy(User.objects.all()),
        form,
        formset,
        form["pin"],
    ]
    assert {type(value) for value in samples} == S._WALK_SETTLED
    monkeypatch.setattr("djust._internal.state.sidecar._WALK_SETTLED", frozenset())
    for value in samples:
        assert S._protect_sidecar_walk(value) is value, type(value)


@pytest.mark.parametrize("value", ["text", 1, b"raw", S.date(2026, 1, 2), S.Decimal("1.5"), [1]])
def test_the_floor_is_still_asked_about_plain_data(monkeypatch, value):
    asked = []
    for module in ("djust._internal.state.sidecar", "djust.serialization"):
        monkeypatch.setattr(f"{module}._protect_sidecar_value", lambda v: asked.append(v) or v)
    assert S._protect_sidecar_walk(value) is value
    assert asked == [value]


def test_a_model_and_a_queryset_are_still_wrapped():
    user = S._protect_sidecar_walk(User(username="a", password="hash"))
    assert type(user) is S._SidecarModelProxy
    with pytest.raises(AttributeError):
        user.password
    assert type(S._protect_sidecar_walk(User.objects.all())) is S._SidecarQuerySetProxy
    assert type(S._protect_sidecar_walk(User.objects)) is S._SidecarQuerySetProxy


def test_an_object_cannot_claim_to_be_settled():
    """The test is ``type()``, which an object does not answer for itself: a model that reports
    another ``__class__`` is still wrapped."""

    class Claims(User):
        class Meta:
            proxy = True
            app_label = "auth"

        @property
        def __class__(self):
            return str

    assert isinstance(Claims(), models.Model)
    assert type(S._protect_sidecar_walk(Claims())) is S._SidecarModelProxy


def test_a_configured_type_is_followed_by_a_live_handle(sensitive_types):
    """The configured types are read on every attribute read, so no handle keeps an old answer."""
    handle = S._SidecarModelProxy(User(username="a", email="a@example.com"))
    assert handle.email == "a@example.com"
    sensitive_types(["EmailField"])
    with pytest.raises(AttributeError):
        handle.email
    assert handle.username == "a"
    sensitive_types([])
    assert handle.email == "a@example.com"


def test_peek_is_the_live_value_and_get_is_a_copy(sensitive_types):
    sensitive_types(["EmailField"])
    cfg = get_config()
    assert cfg.peek("sensitive_field_types") == ["EmailField"]
    assert cfg.peek("sensitive_field_types") is cfg.peek("sensitive_field_types")
    assert cfg.get("sensitive_field_types") is not cfg.peek("sensitive_field_types")
    assert cfg.peek("no_such_key") is None
