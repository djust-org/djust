"""What a template reads off the rows of a QuerySet, against Django's engine.

``DjustTemplateBackend`` turns a QuerySet into rows of plain data before the Rust engine sees it.
A ``.values()`` row came out empty (its keys are not attributes), and a ``Decimal`` or a ``UUID``
came out as text, so ``{% if r.price > 5 %}`` was false for every row. On a LiveView too, a read
through a METHOD of a row (``{{ r.get_shelf.name }}``) printed nothing.
"""

from __future__ import annotations

import html as html_lib
import uuid
from decimal import Decimal

import pytest
from django.db import connection, models

from python.tests.test_queryset_all_traversal_3777 import (
    _backend_render,
    _django_render,
    _liveview_render,
)

REF = uuid.UUID("5b1c9c5e-0000-4000-8000-000000000001")


class RowShelf(models.Model):
    name = models.CharField(max_length=20)

    class Meta:
        app_label = "queryset_row_values"

    def __str__(self) -> str:
        return self.name


class RowItem(models.Model):
    name = models.CharField(max_length=20)
    price = models.DecimalField(max_digits=8, decimal_places=2)
    ref = models.UUIDField(default=uuid.uuid4)
    shelf = models.ForeignKey(RowShelf, on_delete=models.CASCADE, related_name="items")

    class Meta:
        app_label = "queryset_row_values"

    @property
    def doubled(self) -> Decimal:
        return self.price * 2

    def halved(self) -> Decimal:
        return self.price / 2

    @property
    def prices(self) -> list:
        return [self.price, self.doubled]

    def get_shelf(self) -> RowShelf:
        return self.shelf

    def siblings(self):
        return RowItem.objects.filter(shelf=self.shelf).order_by("pk")

    def lines(self) -> list:
        return [{"k": 1}, {"k": 2}]

    def info(self) -> dict:
        return {"a": 1, "shelf": self.shelf}

    def nothing(self) -> None:
        return None

    def with_argument(self, x) -> str:
        return x

    def remove(self) -> RowShelf:
        raise AssertionError("an alters_data method was called")

    remove.alters_data = True

    @property
    def shelves(self) -> list:
        return [self.shelf, self.shelf]

    @property
    def shelf_map(self) -> dict:
        return {"mine": self.shelf}

    @property
    def neighbours(self):
        return self.siblings()


@pytest.fixture
def items(transactional_db):
    with connection.schema_editor() as editor:
        editor.create_model(RowShelf)
        editor.create_model(RowItem)
    try:
        top = RowShelf.objects.create(name="top")
        low = RowShelf.objects.create(name="low")
        RowItem.objects.create(name="pen", price=Decimal("4.50"), ref=REF, shelf=top)
        RowItem.objects.create(name="ink", price=Decimal("12.00"), shelf=low)
        RowItem.objects.create(name="pad", price=Decimal("5.50"), shelf=top)
        yield RowItem.objects.order_by("pk")
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(RowItem)
            editor.delete_model(RowShelf)


def _same_as_django(render, source: str, context) -> str:
    """Render *source* with fresh querysets on both engines; returns what both printed."""
    want = html_lib.unescape(_django_render(source, context()))
    got = html_lib.unescape(render(source, context())).replace("<!--dj-if-->", "")
    assert got == want
    return got


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("{% for r in rows %}{{ r.name }}={{ r.price }},{% endfor %}", "pen=4.50,"),
        ("{{ rows.0.name }}{{ rows.1.price }}", "pen12.00"),
        ("{% for r in rows %}{% if r.price > 5 %}{{ r.name }},{% endif %}{% endfor %}", "ink,pad"),
        (
            "{% for r in rows %}{% for k, v in r.items %}{{ k }}:{{ v }} {% endfor %}{% endfor %}",
            "",
        ),
        ("{% for r in rows|dictsort:'price' %}{{ r.name }},{% endfor %}", "pen,pad,ink"),
        ("{% for n, p in pairs %}{{ n }}{{ p }},{% endfor %}", "pen4.50,ink12.00"),
        ("{{ flat|join:'-' }}", "pen-ink-pad"),
        ("{% for r in named %}{{ r.name }},{% endfor %}", "pen,ink"),
        ("{% for r in totals %}{{ r.shelf__name }}{{ r.n }},{% endfor %}", "low1,top2"),
    ],
)
def test_projection_rows_on_the_backend(items, source, expected) -> None:
    def context() -> dict:
        return {
            "rows": items.values("name", "price"),
            "pairs": items.values_list("name", "price"),
            "flat": items.values_list("name", flat=True),
            "named": items.values_list("name", "price", named=True),
            "totals": RowItem.objects.values("shelf__name")
            .annotate(n=models.Count("pk"))
            .order_by("shelf__name"),
        }

    assert _same_as_django(_backend_render, source, context).startswith(expected)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("{% for r in rows %}{% if r.price > 5 %}{{ r.name }},{% endif %}{% endfor %}", "ink,pad,"),
        ("{% for r in rows %}{% if r.price > limit %}{{ r.name }},{% endif %}{% endfor %}", "ink,"),
        (
            "{% for r in rows %}{% if r.price == pen.price %}{{ r.name }}{% endif %}{% endfor %}",
            "pen",
        ),
        (
            "{% for r in rows %}{% if r.doubled > 10 %}{{ r.name }},{% endif %}{% endfor %}",
            "ink,pad,",
        ),
        ("{% for r in rows %}{% if r.halved > 5 %}{{ r.name }},{% endif %}{% endfor %}", "ink,"),
        ("{% for r in rows %}{% if r.prices.1 > 20 %}{{ r.name }},{% endif %}{% endfor %}", "ink,"),
        ("{% for r in rows %}{% if r.ref == ref %}{{ r.name }}{% endif %}{% endfor %}", "pen"),
        ("{% for r in rows %}{% if r.ref == pen.ref %}{{ r.name }}{% endif %}{% endfor %}", "pen"),
        ("{% for r in rows %}{% if r.ref in refs %}{{ r.name }}{% endif %}{% endfor %}", "pen"),
        ("{% for r in rows %}{{ r.price|add:1 }},{% endfor %}", "5,13,6,"),
        ("{% for r in rows %}{{ r.price|stringformat:'.1f' }},{% endfor %}", "4.5,12.0,5.5,"),
        ("{% for r in rows %}{{ r.price }} {{ r.ref }},{% endfor %}", f"4.50 {REF},"),
        (
            "{% for s in shelves %}{% for r in s.items.all %}{% if r.price > 5 %}{{ r.name }},"
            "{% endif %}{% endfor %}{% endfor %}",
            "pad,ink,",
        ),
    ],
)
def test_decimals_and_uuids_compare_on_the_backend(items, source, expected) -> None:
    def context() -> dict:
        return {
            "rows": items.all(),
            "limit": Decimal("5.5"),
            "pen": RowItem.objects.get(name="pen"),
            "ref": REF,
            "refs": [REF],
            "shelves": RowShelf.objects.order_by("pk"),
        }

    assert _same_as_django(_backend_render, source, context).startswith(expected)


METHOD_READS = [
    "{{ r.get_shelf.name }}",
    "{{ r.get_shelf }}{{ r.get_shelf.name }}",
    "{% for s in r.siblings %}{{ s.name }}{% endfor %}",
    "{% for s in r.siblings %}{{ s.pk }}{{ s.get_shelf.name }}{% endfor %}",
    "{{ r.siblings.count }}{{ r.siblings|length }}",
    "{{ r.siblings.first.name }}{{ r.siblings.0.name }}",
    "{% if r.siblings %}{{ r.siblings.count }}{% endif %}{% for s in r.siblings %}{{ s.name }}"
    "{% endfor %}",
    "{% for l in r.lines %}{{ l.k }}{% endfor %}{{ r.lines.1.k }}",
    "{% for l in r.lines %}{{ l }}{% endfor %}",
    "{{ r.info.a }}{{ r.info.shelf.name }}",
    "{% for s in r.shelves %}{{ s.name }}{% endfor %}",
    "{{ r.shelf_map.mine.name }}",
    "{% for s in r.neighbours %}{{ s.name }}{% endfor %}",
    "{{ r.nothing.name }}{% for x in r.nothing %}{{ x.name }}{% endfor %}",
    "{{ r.with_argument.x }}{% for x in r.with_argument %}{{ x.y }}{% endfor %}",
    "{{ r.remove.name }}{% for x in r.remove %}{{ x.name }}{% endfor %}",
]


@pytest.mark.parametrize("shape", ["QuerySet", "list"])
@pytest.mark.parametrize("render", [_backend_render, _liveview_render])
@pytest.mark.parametrize("read", METHOD_READS)
def test_reads_through_a_method_of_a_row(items, read, render, shape) -> None:
    def context() -> dict:
        return {"rows": items.all() if shape == "QuerySet" else list(items)}

    _same_as_django(render, "{% for r in rows %}[" + read + "]{% endfor %}", context)


def test_a_method_result_still_goes_through_the_serialization_gate(items, monkeypatch) -> None:
    """A field the related model excludes is not shipped because a method led to it."""
    from djust._rust import serialize_queryset
    from djust.optimization.codegen import compile_serializer, generate_serializer_code

    monkeypatch.setattr(RowShelf, "djust_exclude_fields", ("name",), raising=False)
    paths = ["get_shelf.name", "get_shelf.pk"]
    pen = items[0]
    expected = [{"get_shelf": {"pk": pen.shelf.pk}}]
    assert serialize_queryset([pen], paths) == expected
    serializer = compile_serializer(
        generate_serializer_code("RowItem", paths, "ser_gate"), "ser_gate"
    )
    assert [serializer(pen)] == expected


def test_a_custom_callable_still_gets_the_rows_as_dicts(items) -> None:
    """``value["name"]`` works in a filter handed a QuerySet's rows on the backend."""
    from djust._rust import serialize_queryset

    rows = serialize_queryset(list(items), ["name", "price", "ref"], keep_types=True)
    assert rows[0] == {"name": "pen", "price": Decimal("4.50"), "ref": str(REF)}
    # A LiveView's rows go to the client: text, as before.
    rows = serialize_queryset(list(items), ["name", "price", "ref"])
    assert rows[0] == {"name": "pen", "price": "4.50", "ref": str(REF)}
