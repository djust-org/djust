"""What a template reads off the rows of a QuerySet, against Django's engine.

``DjustTemplateBackend`` turns a QuerySet into rows of plain data before the Rust engine sees it.
A ``.values()`` row came out empty: its keys are not attributes.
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
    want = _django_render(source, context())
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
