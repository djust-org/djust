"""A QuerySet row equals the model it stands for, as in Django (#4502).

A row crosses to the Rust engine as a map of the fields the template reads. ``==`` compared that
map with a model of the context key by key, so ``{% if row == request.user %}`` was never true with
``DjustTemplateBackend``. ``==``, ``!=``, ``in`` and ``not in`` now go by the concrete model and the
primary key, and a row that is compared carries both. What Django's engine renders is the
definition of correct, for the backend and for a LiveView.
"""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import Group, User
from django.utils.functional import SimpleLazyObject

from djust import _rust
from djust.optimization.codegen import compile_serializer, generate_serializer_code
from python.tests.test_queryset_all_traversal_3777 import (
    _backend_render,
    _django_render,
    _liveview_render,
)


class ProxyUser(User):
    class Meta:
        proxy = True
        app_label = "auth"


def users():
    return User.objects.order_by("pk")


@pytest.fixture
def world(db):
    staff, ops = Group.objects.create(name="staff"), Group.objects.create(name="ops")
    ann, bob = User.objects.create(username="ann"), User.objects.create(username="bob")
    ann.groups.add(staff)
    return {"ann": ann, "bob": bob, "staff": staff, "ops": ops}


EACH = "{% for r in rows %}{{ r.username }}{% if COND %}Y{% else %}-{% endif %}{% endfor %}"

#: name -> (template, the context's extra names, the expected text)
CASES = {
    "row == model": (EACH.replace("COND", "r == me"), {}, "annYbob-"),
    "model == row": (EACH.replace("COND", "me == r"), {}, "annYbob-"),
    "row != model": (EACH.replace("COND", "r != me"), {}, "ann-bobY"),
    "no field read": (
        "{% for r in rows %}{% if r == me %}Y{% else %}-{% endif %}{% endfor %}",
        {},
        "Y-",
    ),
    "lazy user": (
        EACH.replace("COND", "r == lazy"),
        {"lazy": lambda w: SimpleLazyObject(lambda: User.objects.get(username="ann"))},
        "annYbob-",
    ),
    "proxy model": (
        EACH.replace("COND", "r == proxy"),
        {"proxy": lambda w: ProxyUser.objects.get(username="ann")},
        "annYbob-",
    ),
    "another model, same pk": (EACH.replace("COND", "r == staff"), {}, "ann-bob-"),
    "row in queryset": (
        EACH.replace("COND", "r in some"),
        {"some": lambda w: User.objects.filter(username="bob")},
        "ann-bobY",
    ),
    "row not in list": (
        EACH.replace("COND", "r not in some"),
        {"some": lambda w: [w["ann"]]},
        "ann-bobY",
    ),
    "row in set": (EACH.replace("COND", "r in some"), {"some": lambda w: {w["ann"]}}, "annYbob-"),
    "row in dict": (
        EACH.replace("COND", "r in some"),
        {"some": lambda w: {w["ann"]: 1}},
        "annYbob-",
    ),
    "row not in dict": (
        EACH.replace("COND", "r not in some"),
        {"some": lambda w: {w["ann"]: 1}},
        "ann-bobY",
    ),
    "model in rows": (
        "{% for r in rows %}{{ r.username }}{% endfor %}{% if me in rows %}Y{% endif %}"
        "{% if staff in rows %}wrong{% endif %}",
        {},
        "annbobY",
    ),
    "row by index": (
        "{% if me == rows.0 %}Y{% endif %}{% if me == rows.1 %}wrong{% endif %}",
        {},
        "Y",
    ),
    "relation loop": (
        "{% for g in me.groups.all %}{% if g == staff %}Y{% endif %}{% endfor %}",
        {},
        "Y",
    ),
    "relation of a row": (
        "{% for r in rows %}{% if staff in r.groups.all %}Y{% else %}-{% endif %}{% endfor %}",
        {},
        "Y-",
    ),
    "first of a relation": (
        "{% for r in rows %}{% if r.groups.first == staff %}Y{% else %}-{% endif %}{% endfor %}",
        {},
        "Y-",
    ),
    "and / or": (EACH.replace("COND", "r == me or r == bob and not r != bob"), {}, "annYbobY"),
    "plain values": (
        EACH.replace("COND", "r.username == name"),
        {"name": lambda w: "bob"},
        "ann-bobY",
    ),
    "a dict is not a row": (
        "{% for r in maps %}{% if r == me %}wrong{% else %}-{% endif %}{% endfor %}",
        {
            "maps": lambda w: [
                {"id": w["ann"].pk, "pk": w["ann"].pk, "__str__": "ann", "__model__": "User"}
            ]
        },
        "-",
    ),
}


def context_for(world, extra):
    names = {"rows": users(), "me": world["ann"], "bob": world["bob"], "staff": world["staff"]}
    return {**names, **{name: make(world) for name, make in extra.items()}}


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("render", [_django_render, _backend_render, _liveview_render])
def test_comparison(world, name, render):
    source, extra, expected = CASES[name]
    # A LiveView marks an untaken `{% if %}` with a comment.
    text = re.sub("<!--.*?-->", "", render(source, context_for(world, extra)))
    assert text == expected


def _unsaved():
    return {"rows": users(), "new": User(username="new")}


@pytest.mark.parametrize("render", [_django_render, _backend_render, _liveview_render])
def test_an_unsaved_model_equals_no_row(world, render):
    source = EACH.replace("COND", "r == new") + "{% if new == new %}same{% endif %}"
    assert render(source, _unsaved()) == "ann-bob-same"


def test_what_a_comparison_asks_of_a_row():
    def paths(source):
        return {k: sorted(set(v)) for k, v in _rust.extract_template_variables(source).items()}

    row = "{%% for r in rows %%}%s{%% endfor %%}"
    # Beside a field read, the row carries its identity; alone it is whole already.
    assert paths(row % "{{ r.name }}{% if r == me %}Y{% endif %}")["rows"] == ["__str__", "name"]
    assert paths(row % "{% if r == me %}Y{% endif %}")["rows"] == []
    assert paths(row % "{% if r.team == t %}Y{% endif %}")["rows"] == ["team", "team.__str__"]
    # A literal is no row, and a truth test compares nothing.
    assert paths(row % '{% if r.status == "paid" %}Y{% endif %}')["rows"] == ["status"]
    assert paths(row % "{% if r.status and r.team %}Y{% endif %}")["rows"] == ["status", "team"]


@pytest.mark.parametrize("engine", ["rust", "python"])
def test_a_compared_name_ships_a_model_or_its_plain_value(world, engine):
    """The two serializers answer ``<name>.__str__`` alone alike."""
    paths = ["username", "username.__str__", "last_login", "last_login.__str__"]
    paths += ["is_active", "is_active.__str__", "groups.first", "groups.first.__str__"]
    if engine == "rust":
        row = _rust.serialize_queryset([world["ann"]], paths, None, keep_types=True)[0]
    else:
        code = generate_serializer_code("User", paths, "serialize_user")
        row = compile_serializer(code, "serialize_user")(world["ann"])
    assert row["username"] == "ann" and row["is_active"] is True
    assert row.get("last_login") is None
    group = row["groups"]["first"]
    assert (group["pk"], group["__str__"]) == (world["staff"].pk, "staff")
    assert group["__model__"] == "Group" and group["__model__"].label == "auth.Group"


@pytest.mark.parametrize("engine", ["rust", "python"])
def test_a_compared_method_that_returns_a_model(world, engine, monkeypatch):
    calls = []

    def boss(self):
        calls.append(self.pk)
        return world["bob"]

    monkeypatch.setattr(User, "boss", boss, raising=False)
    paths = ["boss", "boss.__str__"]
    if engine == "rust":
        row = _rust.serialize_queryset([world["ann"]], paths, None, keep_types=True)[0]
    else:
        code = generate_serializer_code("User", paths, "serialize_user")
        row = compile_serializer(code, "serialize_user")(world["ann"])
    assert (row["boss"]["pk"], row["boss"]["__str__"]) == (world["bob"].pk, "bob")
    assert calls == [world["ann"].pk]


def test_the_model_name_marker_is_one_per_class_and_copies():
    import copy
    import pickle

    from djust.serialization import ModelName, _model_name

    marker = _model_name(ProxyUser)
    assert marker == "ProxyUser" and marker.label == "auth.User"
    assert _model_name(ProxyUser) is marker
    for twin in (copy.copy(marker), copy.deepcopy(marker), pickle.loads(pickle.dumps(marker))):
        assert type(twin) is ModelName and twin == marker and twin.label == "auth.User"


def test_a_compared_relation_is_read_with_the_rows(world, django_assert_num_queries):
    """``r.content_type == ct`` runs no query per row."""
    from django.contrib.auth.models import Permission
    from django.contrib.contenttypes.models import ContentType

    ct = ContentType.objects.get_for_model(User)
    source = "{% for p in rows %}{% if p.content_type == ct %}Y{% else %}-{% endif %}{% endfor %}"
    rows = Permission.objects.order_by("pk")
    expected = _django_render(source, {"rows": rows.all(), "ct": ct})
    assert "Y" in expected and "-" in expected
    with django_assert_num_queries(1):
        assert _backend_render(source, {"rows": rows.all(), "ct": ct}) == expected
