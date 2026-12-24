"""Form widget and relation-select bugs from the full review."""

from __future__ import annotations

import re

import pytest
from django import forms

from djust.components.forms import ForeignKeySelect, ManyToManySelect
from djust.frameworks import get_adapter

CHOICES = [("a", "A"), ("b", "B")]


def draw(field, value="", **kwargs):
    return get_adapter("plain").render_field(field, "f", value, [], **kwargs)


@pytest.mark.parametrize(
    "field, tag",
    [
        (forms.URLField(), 'type="url"'),
        (forms.TimeField(), 'type="time"'),
        (forms.FileField(), 'type="file"'),
        (forms.CharField(widget=forms.Select(choices=CHOICES)), "<select"),
        (forms.IntegerField(widget=forms.RadioSelect(choices=CHOICES)), 'type="radio"'),
        (forms.CharField(), 'type="text"'),
        (forms.DateField(), 'type="date"'),
        (forms.ChoiceField(choices=CHOICES), "<select"),
    ],
)
def test_the_widget_decides_the_control(field, tag):
    html = draw(field, "a")
    assert tag in html
    assert ("A" in re.sub("<[^>]*>", "", html)) == bool(getattr(field.widget, "choices", None))


@pytest.mark.parametrize(
    "field",
    [
        forms.CharField(widget=forms.HiddenInput, help_text="help"),
        forms.IntegerField(widget=forms.HiddenInput),
        forms.ChoiceField(choices=CHOICES, widget=forms.HiddenInput),
        forms.BooleanField(widget=forms.HiddenInput),
    ],
)
def test_a_hidden_field_is_only_a_hidden_input(field):
    assert draw(field, "a") == '<input type="hidden" name="f" id="id_f" value="a" />'


@pytest.mark.parametrize(
    "field",
    [
        forms.CharField(disabled=True),
        forms.BooleanField(disabled=True),
        forms.ChoiceField(choices=CHOICES, disabled=True),
        forms.ChoiceField(choices=CHOICES, widget=forms.RadioSelect, disabled=True),
    ],
)
def test_a_disabled_field_is_disabled(field):
    assert "disabled" in draw(field)


def test_zero_is_a_value():
    assert 'value="0"' in draw(forms.IntegerField(), 0)


class Rows(list):
    """Enough of a queryset for the two components."""

    def __getitem__(self, item):
        return (
            Rows(super().__getitem__(item))
            if isinstance(item, slice)
            else super().__getitem__(item)
        )


class Row:
    def __init__(self, pk):
        self.pk = pk

    def __str__(self):
        return f"row {self.pk}"


ROWS = Rows([Row(1), Row(2), Row(3)])


def test_the_relation_selects_name_plain_handlers():
    """``name(value)`` sent the word "value", or the value twice."""
    many = {"queryset": ROWS, "searchable": True}
    drawn = [
        ForeignKeySelect(name="x", **many).render(),
        ManyToManySelect(name="x", **many).render(),
        ManyToManySelect(name="x", render_as="checkboxes", **many).render(),
    ]
    events = set(re.findall(r'(dj-(?:change|input|click)="[^"]*")', "".join(drawn)))
    assert events == {'dj-change="select"', 'dj-input="search"', 'dj-change="set_checked"'}


def test_a_multi_select_keeps_what_it_does_not_show():
    changes = []
    component = ManyToManySelect(name="x", queryset=ROWS, values=[1, 9], on_change=changes.append)
    component.select(["2", "3"])
    assert component.values == [9, 2, 3]
    component.select([])
    assert component.values == [9]
    assert changes == [[9, 2, 3], [9]]


def test_a_checkbox_sets_its_own_state():
    component = ManyToManySelect(name="x", queryset=ROWS, values=[1])
    for _ in range(2):  # sent twice, it stays checked
        component.set_checked(True, "2")
        assert component.values == [1, 2]
    component.set_checked(False, "1")
    assert component.values == [2]
