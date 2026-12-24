"""Data table bugs from the full review: lost row edits, shifted headers, column order."""

from __future__ import annotations

import re

import pytest

from djust.components.mixins.data_table import DataTableMixin
from djust.components.templatetags.djust_components import data_table

COLUMNS = [
    {"key": "a", "label": "A", "stats": True},
    {"key": "b", "label": "B"},
    {"key": "c", "label": "C"},
]
ROWS = [{"id": 1, "a": 1, "b": None, "c": "x"}, {"id": 2, "a": 2, "b": "y", "c": "z"}]


def draw(**kwargs):
    return str(data_table(**{"rows": ROWS, "columns": COLUMNS, "row_key": "id", **kwargs}))


def widths(html):
    """The number of columns each table row covers."""
    out = []
    for row in re.findall(r"<tr.*?</tr>", html, re.S):
        cells = re.findall(r"<t[hd]\b[^>]*>", row)
        assert not any("rowspan" in cell for cell in cells)
        spans = [re.search(r'colspan="(\d+)"', cell) for cell in cells]
        out.append(sum(int(span.group(1)) if span else 1 for span in spans))
    return out


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"selectable": True, "expandable": True},
        {"row_drag": True, "editable_rows": True},
        {"computed_columns": [{"key": "s", "label": "S", "expression": "a"}]},
        {"columns": [COLUMNS[1], COLUMNS[0], COLUMNS[2]]},
    ],
)
def test_every_row_covers_the_same_columns(extra):
    html = draw(
        column_groups=[{"label": "G", "columns": ["b", "c"]}],
        footer_aggregations={"a": "sum"},
        column_stats={"a": {"count": 2, "min": 1, "max": 2, "avg": 1.5}},
        **extra,
    )
    assert "data-table-stats-row" in html and "data-table-footer-row" in html
    assert len(set(widths(html))) == 1, widths(html)


def test_a_group_spans_only_neighbours():
    html = draw(
        columns=[COLUMNS[1], COLUMNS[0], COLUMNS[2]],
        column_groups=[{"label": "G", "columns": ["b", "c"]}],
    )
    assert html.count("data-table-column-group") == 2


def test_select_all_is_over_the_checkboxes():
    html = draw(selectable=True, expandable=True)
    assert html.index("data-table-expand-col") < html.index("data-table-select-all")


def test_an_edited_row_is_a_form():
    html = draw(editable_rows=True, editing_rows=["1"])
    form = re.search(r'<form id="([^"]+)" dj-submit="on_table_row_save"[^>]*>', html)
    assert form and 'dj-value-value="1"' in form.group(0)
    inputs = re.findall(r"<input[^>]*>", html)
    assert [re.search(r'name="([^"]+)"', i).group(1) for i in inputs] == [
        "cell_a",
        "cell_b",
        "cell_c",
    ]
    assert all(f'form="{form.group(1)}"' in i for i in inputs)
    assert 'value="None"' not in html


class Table(DataTableMixin):
    table_columns = COLUMNS

    def handle_row_save(self, row_key, data):
        self.saved = (row_key, data)


@pytest.fixture
def table():
    view = Table()
    view.init_table_state()
    return view


def shown(view):
    cols = view.get_table_context()["columns"]
    return [c["key"] for c in cols if not c.get("hidden")]


def test_saving_a_row_hands_over_its_inputs(table):
    table.table_editing_rows = ["1"]
    table.on_table_row_save("1", cell_a="5", cell_value="v", other="x")
    assert table.saved == ("1", {"a": "5", "value": "v"})
    assert table.table_editing_rows == []


def test_the_users_columns_are_drawn(table):
    table.on_table_reorder("c,a,b")
    assert shown(table) == ["c", "a", "b"]
    table.on_table_visibility("c,b")
    assert shown(table) == ["c", "b"]
    # The hidden column keeps its place, and an unknown name is ignored.
    table.on_table_reorder("b,nope,c")
    assert shown(table) == ["b", "c"]
    table.on_table_visibility("a,b,c")
    assert shown(table) == ["b", "a", "c"]
    assert Table.table_columns is COLUMNS and "hidden" not in COLUMNS[0]


def test_a_column_added_later_is_shown_last(table):
    table.on_table_visibility("a,b")
    table.table_columns = [{"key": "new"}, *COLUMNS]
    assert shown(table) == ["a", "b", "new"]


def test_a_hidden_column_stays_on_the_menu(table):
    table.on_table_visibility("a,b")
    html = draw(columns=table.get_table_context()["columns"], column_visibility=True)
    assert re.search(r'<input type="checkbox" data-col-key="c">', html)
    assert re.search(r'<input type="checkbox" checked data-col-key="a">', html)
    assert "<td>x</td>" not in html
