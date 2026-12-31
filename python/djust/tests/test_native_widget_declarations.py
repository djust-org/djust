"""Template rendering and static widget diagnostics."""

import json
from html.parser import HTMLParser

import pytest
from django.template import Engine, TemplateSyntaxError

from djust._internal.render.template_bindings import scan_source
from djust._widget_checks import widget_inventory
from djust.checks.bindings import OwnerReport, _widget_messages
from djust.templatetags.djust_widgets import djust_widget
from djust.widgets import widget_assets


class Markup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict]] = []

    def handle_starttag(self, tag, attrs) -> None:
        self.tags.append((tag, dict(attrs)))


def test_widget_render_has_separate_owners_and_escapes_json() -> None:
    props = {"label": 'Quoted "value" <test> & another'}
    markup = Markup()
    markup.feed(djust_widget("notes-editor", id="notes", props=props, on_save="save_notes"))
    (_, wrapper), (_, mount) = markup.tags
    assert wrapper["dj-hook"] == "DjustWidget"
    assert wrapper["dj-key"] == "notes"
    assert json.loads(wrapper["dj-hook-value-props"]) == props
    assert json.loads(wrapper["dj-hook-value-events"]) == {"save": "save_notes"}
    assert mount == {"id": "notes-mount", "dj-update": "ignore", "dj-hook-target": "mount"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "unregistered"},
        {"id": "space separated"},
        {"props": {"amount": float("nan")}},
        {"props": {"text": "x" * 65_536}},
        {"on_save": "invalid.handler"},
    ],
)
def test_widget_render_rejects_invalid_inputs(overrides) -> None:
    arguments = {"name": "notes-editor", "id": "notes", "props": {}}
    with pytest.raises(TemplateSyntaxError):
        djust_widget(**(arguments | overrides))


def test_registry_requires_static_paths(settings) -> None:
    settings.DJUST_WIDGETS = {
        "notes-editor": "app/override.js",
        "remote": "https://somewhere.example/widget.js",
        "parent": "../widget.js",
        "chart": "app/chart.min.js",
    }
    assets, errors = widget_assets()
    assert len(errors) == 3
    assert assets == {"notes-editor": "djust/widgets/notes.js", "chart": "app/chart.min.js"}


def test_shared_inventory_reports_duplicate_ids_actions_and_missing_assets(settings) -> None:
    settings.DJUST_WIDGETS = {"missing-asset": "app/missing.js"}
    source = """{% load djust_widgets %}
    <main dj-root>
      {% if want_notes %}
        {% djust_widget "notes-editor" id="notes" props=props on_save="save_notes" %}
      {% else %}
        {% djust_widget "notes-editor" id="notes" props=props on_save=handler %}
      {% endif %}
      {% djust_widget "missing-asset" id="notes" props=props on_save="unknown" %}
      {% djust_widget "unknown" id="different" props=props %}
      {% for item in items %}{% djust_widget "notes-editor" id="fixed" props=props %}{% endfor %}
    </main>"""
    engine = Engine(libraries={"djust_widgets": "djust.templatetags.djust_widgets"})
    scan = scan_source(engine, engine.from_string(source), "demo", "demo.html", source)
    entries = widget_inventory(scan.widgets, handlers={"save_notes"})
    assert [entry["status"] for entry in entries] == [
        "literal",
        "unresolved",
        "invalid",
        "invalid",
        "invalid",
    ]
    assert entries[1]["actions"] == {"save": None}
    assert len(entries[2]["findings"]) == 3
    report = OwnerReport(type("DemoView", (), {}), "demo", "demo.html", widgets=entries)
    messages = _widget_messages([report])
    assert [message.line_number for message in messages] == [8, 8, 8, 9, 10]
    assert all(message.id == "djust.T032" for message in messages)
