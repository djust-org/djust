"""Template checks and audit for browser-local declarations."""

import json
from io import StringIO

from django.core.management import call_command
from django.template import Engine

from djust._internal.render.template_bindings import scan_source
from djust.checks.bindings import OwnerReport, _local_messages
from djust.js import JS
from djust.live_view import LiveView


class LocalDeclarationAuditView(LiveView):
    template = """<section dj-root data-dj-local='{"open":false,"tab":"audit_seed"}'>
      <button dj-click='[["toggle_local",{"key":"open"}],["push",{"event":"save","value":{"text":"audit_payload"}}]]'
              aria-expanded="false" data-dj-local-bind='{"aria-expanded":"open"}'>Open</button>
      <div data-dj-local-bind='{"hidden":["ne","tab","{{ current }}"]}'></div>
    </section>"""


def test_local_checks_find_literal_errors_with_locations_and_hints() -> None:
    source = """<section dj-root data-dj-local='{"open":false,"tab":"main"}'>
      <button data-dj-local-bind='{"aria-pressed":"open"}' aria-pressed="true"></button>
      <button data-dj-local-bind='{"aria-expanded":"tab","style":"open"}'></button>
      <button dj-click='[["set_local",{"key":"open","value":"redacted"}]]'></button>
      <div data-dj-local='["not an object"]'></div>
    </section>"""
    engine = Engine()
    scan = scan_source(engine, engine.from_string(source), "test", "test.html", source)
    report = OwnerReport(
        LocalDeclarationAuditView, "test", "test.html", local_declarations=scan.local_declarations
    )
    messages = _local_messages([report])
    assert [message.line_number for message in messages] == [2, 3, 3, 4, 5]
    assert all(message.id == "djust.T031" for message in messages)
    assert all(message.file_path == "test.html" and message.hint for message in messages)
    assert "redacted" not in "".join(str(message) for message in messages)


def test_local_audit_lists_sinks_and_server_events_without_values() -> None:
    output = StringIO()
    call_command(
        "djust_audit",
        app_label=__name__.split(".")[0],
        json_output=True,
        skip_checks=True,
        stdout=output,
    )
    result = json.loads(output.getvalue())
    audit = next(
        entry for entry in result["audits"] if entry["class"].endswith(".LocalDeclarationAuditView")
    )
    scope, command, button, panel = audit["browser_local"]
    assert scope["kind"] == "scope"
    assert command["server_events"] == ["save"]
    assert button["sinks"] == ["aria-expanded"]
    assert panel["sinks"] == ["hidden"]
    assert panel["status"] == "unresolved"
    assert all(not entry["findings"] for entry in audit["browser_local"])
    local_json = json.dumps(audit["browser_local"])
    assert "audit_seed" not in local_json
    assert "audit_payload" not in local_json


def test_python_command_helpers_use_the_same_wire_format() -> None:
    assert JS.set_local("tab", "details").toggle_local("open").ops == [
        ["set_local", {"key": "tab", "value": "details"}],
        ["toggle_local", {"key": "open"}],
    ]


def test_optimistic_helpers_add_the_flag_only_when_asked() -> None:
    chain = JS.toggle_local("liked", optimistic=True).set_local("tab", "a", optimistic=True)
    assert chain.push("like").ops == [
        ["toggle_local", {"key": "liked", "optimistic": True}],
        ["set_local", {"key": "tab", "value": "a", "optimistic": True}],
        ["push", {"event": "like"}],
    ]
    assert JS.set_local("tab", "a", optimistic=False).ops == [
        ["set_local", {"key": "tab", "value": "a"}]
    ]


def test_an_optimistic_command_needs_a_later_push() -> None:
    write = '["toggle_local",{"key":"liked","optimistic":true}]'
    push = '["push",{"event":"like"}]'
    source = f"""<section dj-root data-dj-local='{{"liked":false}}'>
      <button dj-click='[{write},{push}]'></button>
      <button dj-click='[{push},{write}]'></button>
      <button dj-click='[{write}]'></button>
      <button dj-click='[["toggle_local",{{"key":"liked","optimistic":"true"}}],{push}]'></button>
    </section>"""
    engine = Engine()
    scan = scan_source(engine, engine.from_string(source), "test", "test.html", source)
    report = OwnerReport(
        LocalDeclarationAuditView, "test", "test.html", local_declarations=scan.local_declarations
    )
    messages = _local_messages([report])
    assert [message.line_number for message in messages] == [3, 4, 5]
