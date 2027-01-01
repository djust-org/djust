"""Rows a template reads only plain columns off reach the engine as plain data.

The output must not depend on it: each case renders once with the plain rows and
once with the floor proxies they replace, and both must match.
"""

# ruff: noqa: F811
from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

import pytest
from django.contrib.auth.models import User
from django.db import models
from django.test import override_settings
from django.utils.safestring import mark_safe

from djust._internal.render import plain_columns as _plain_columns
from djust._internal.render.plain_columns import column_rows, plain_column_loops
from djust.live_view import LiveView
from djust.mixins import rust_bridge
from djust.testing import LiveViewTestClient
from python.tests._scratch_models_3888 import scratch_models  # noqa: F401


def _render(source: str, context: dict) -> str:
    class _V(LiveView):
        exposure_policy = "explicit"
        template = f"<div dj-root>{source}</div>"

        def get_context_data(self, **kwargs):
            values = super().get_context_data(**kwargs)
            values.update(context)
            return values

    client = LiveViewTestClient(_V)
    client.mount()
    return client.render()


@pytest.fixture
def taken(monkeypatch):
    """The names whose rows went to the engine as plain data."""
    names = []

    def spy(value, columns):
        rows = column_rows(value, columns)
        if rows is not None:
            names.append(columns)
        return rows

    monkeypatch.setattr(rust_bridge, "column_rows", spy)
    return names


def _both(source, context, monkeypatch, taken):
    plain = _render(source, context)
    assert taken, "the plain rows were not used"
    monkeypatch.setattr(rust_bridge, "column_rows", lambda value, columns: None)
    proxied = _render(source, context)
    return plain, proxied


@pytest.fixture
def entries(scratch_models):
    class PlainEntry(models.Model):
        title = models.CharField(max_length=80)
        count = models.IntegerField(null=True)
        ratio = models.FloatField()
        price = models.DecimalField(max_digits=12, decimal_places=2)
        done = models.BooleanField()
        day = models.DateField()
        at = models.DateTimeField(null=True)
        hour = models.TimeField()
        took = models.DurationField()
        uid = models.UUIDField()
        owner = models.ForeignKey(User, models.CASCADE, related_name="+")

        class Meta:
            app_label = "auth"
            managed = False

    common = {
        "ratio": 1234.5,
        "price": Decimal("1234.50"),
        "day": dt.date(2026, 2, 3),
        "hour": dt.time(4, 5, 6),
        "took": dt.timedelta(hours=1, seconds=5),
        "uid": uuid.UUID(int=7),
        "owner_id": 3,
    }
    return [
        PlainEntry(
            pk=1,
            title="<b>&",
            count=1234567,
            done=True,
            at=dt.datetime(2026, 2, 3, 4, 5, tzinfo=dt.timezone.utc),
            **common,
        ),
        PlainEntry(pk=2, title="", count=None, done=False, at=None, **common),
    ]


COLUMNS = "id title count ratio price done day at hour took uid owner_id".split()
READS = [
    *["{{ e.%s }}" % name for name in COLUMNS],
    *["{{ e.%s|default:'none' }}" % name for name in COLUMNS],
    "{{ e.title|upper }}{{ e.title|length }}{{ e.title|default:e.count }}",
    "{{ e.day|date:'Y-m-d' }}{{ e.at|date:'c' }}{{ e.hour|time:'H:i' }}",
    "{{ e.price|floatformat:1 }}{{ e.count|add:1 }}",
    "{% if e.done and e.count > 5 %}yes{% else %}no{% endif %}",
    "{% if e.at %}{{ forloop.counter }}{% endif %}",
    "{% with t=e.title %}{{ t }}{% endwith %}{% cycle 'a' e.title %}",
    "{% for c in e.title %}[{{ c }}]{% endfor %}",
]


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("config", [{}, {"USE_THOUSAND_SEPARATOR": True, "LANGUAGE_CODE": "de"}])
def test_a_column_renders_as_it_does_off_the_proxy(entries, read, config, monkeypatch, taken):
    source = "{% if es %}{{ es|length }}{% endif %}{% for e in es %}<p>" + read + "</p>{% endfor %}"
    with override_settings(TIME_ZONE="America/New_York", USE_TZ=True, **config):
        plain, proxied = _both(source, {"es": entries}, monkeypatch, taken)
    assert plain == proxied


def test_a_queryset_costs_the_same_query(db, django_assert_num_queries, monkeypatch, taken):
    User.objects.create(username="ada", email="a@example.com")
    source = "{% for u in users %}{{ u.username }} {{ u.email }}{% empty %}none{% endfor %}"
    view_context = {"users": User.objects.order_by("pk")}
    with django_assert_num_queries(1):
        rows = column_rows(view_context["users"], frozenset({"username", "email"}))
    assert rows == [{"username": "ada", "email": "a@example.com"}]
    plain, proxied = _both(source, view_context, monkeypatch, taken)
    assert plain == proxied and "ada a@example.com" in plain


ALLOWED = [
    "{% for u in us %}{{ u.email }}{% endfor %}",
    "{% for u in us reversed %}{{ u.email }}{% endfor %}",
    "{% if us and not hidden %}{{ us|length }}{% endif %}{% for u in us %}{{ u.email }}{% endfor %}",
    "{% if us|length > 3 %}many{% endif %}{% for u in us %}{{ u.email }}{% endfor %}",
    "{% for u in us %}{% url 'user' u.email %}{{ u.email|default:'u' }}{% endfor %}",
    "{% verbatim %}{{ us }}{% endverbatim %}{% for u in us %}{{ u.email }}{% endfor %}",
    "{% comment %}{{ us.0 }}{% endcomment %}{% for u in us %}{{ u.email }}{% endfor %}",
    "{# us.0 #}{% for u in us %}{{ u.email }}{% endfor %}",
]
REFUSED = [
    "{{ u }}",
    "{{ u|upper }}",
    "{{ u.email }}{{ u.groups.count }}",
    "{% if u == me %}x{% endif %}{{ u.email }}",
    "{% if u in chosen %}x{% endif %}{{ u.email }}",
    "{% with v=u %}{{ v.email }}{% endwith %}",
    "{% url 'user' u %}{{ u.email }}",
    "{{ u.email|default:u }}",
    "{% include partial %}{{ u.email }}",
    "{% ifchanged u.email %}x{% endifchanged %}",
    "{% some_tag %}{{ u.email }}",
    "{% debug %}{{ u.email }}",
    "{% for g in u %}{{ g.email }}{% endfor %}",
]
REFUSED_ROOT = [
    "{{ us }}",
    "{{ us.0.email }}",
    "{{ us.count }}",
    "{{ us|first }}",
    "{{ us|length:1 }}",
    "{% if me in us %}x{% endif %}",
    "{% if us == them %}x{% endif %}",
    "{% with all=us %}x{% endwith %}",
    "{% for u in us|slice:':2' %}{{ u.email }}{% endfor %}",
    "{% for u in us.all %}{{ u.email }}{% endfor %}",
    "{% regroup us by email as g %}",
]


@pytest.mark.parametrize("source", ALLOWED)
def test_a_list_read_by_column_is_plain(source):
    assert plain_column_loops(source) == {"us": frozenset({"email"})}


@pytest.mark.parametrize(
    "source",
    ["{% for u in us %}" + body + "{% endfor %}" for body in REFUSED]
    + ["{% for u in us %}{{ u.email }}{% endfor %}" + rest for rest in REFUSED_ROOT],
)
def test_any_other_use_of_the_list_or_a_row_keeps_the_proxies(source):
    assert "us" not in plain_column_loops(source)


def test_a_djust_tag_is_known_and_a_name_in_its_strings_counts(monkeypatch):
    monkeypatch.setattr(_plain_columns, "_djust_tags", frozenset({"known"}))
    loop = "{% for u in us %}{{ u.email }}{% endfor %}"
    assert plain_column_loops("{% known x=1 %}" + loop) == {"us": frozenset({"email"})}
    assert plain_column_loops("{% known rows='us' %}" + loop) == {}
    assert plain_column_loops("{% unknown x=1 %}" + loop) == {}


def test_the_floor_and_unusual_rows_keep_the_proxies(db):
    User.objects.create(username="ada", password="hash")
    users = User.objects.order_by("pk")
    assert column_rows(users, frozenset({"username"})) is not None
    # a field the floor hides, a method, a relation, a name that is no column
    for name in ("password", "get_full_name", "groups", "nope", "_state"):
        assert column_rows(users.all(), frozenset({name})) is None, name
    # a deferred column would be a query per row
    assert column_rows(users.only("username"), frozenset({"email"})) is None
    assert column_rows(users.values("username"), frozenset({"username"})) is None
    # a value the program replaced with something that is not plain data
    user = users.get()
    user.username = mark_safe("<b>ada</b>")
    assert column_rows([user], frozenset({"username"})) is None
    assert column_rows([user, object()], frozenset({"email"})) is None


def test_a_hidden_field_stays_hidden(db):
    User.objects.create(username="ada", password="SECRET-HASH")
    source = "{% for u in users %}{{ u.username }}[{{ u.password }}]{% endfor %}"
    html = _render(source, {"users": User.objects.all()})
    assert "ada[]" in html and "SECRET-HASH" not in html


def test_an_excluded_field_stays_hidden(scratch_models):
    class PlainSecret(models.Model):
        djust_exclude_fields = ("salary",)
        name = models.CharField(max_length=20)
        salary = models.IntegerField()

        class Meta:
            app_label = "auth"
            managed = False

    rows = [PlainSecret(pk=1, name="ada", salary=987654)]
    assert column_rows(rows, frozenset({"name", "salary"})) is None
    source = "{% for r in rows %}{{ r.name }}[{{ r.salary }}]{% endfor %}"
    assert "987654" not in _render(source, {"rows": rows})
