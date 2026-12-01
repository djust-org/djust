"""Temporary template surface for the widget adapter spike."""

import json
import re
from typing import Any

from django import template
from django.template import TemplateSyntaxError
from django.utils.html import format_html
from django.utils.safestring import SafeString

register = template.Library()
IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
EVENT_NAME = re.compile(r"[a-z][a-z0-9_]*")


@register.simple_tag
def widget(name: str, *, id: str, props: dict[str, Any], **actions: str) -> SafeString:
    """Render the patched wrapper and its renderer-owned mount."""
    if not all(isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (name, id)):
        raise TemplateSyntaxError("widget requires a component name and a stable HTML id")
    if not isinstance(props, dict):
        raise TemplateSyntaxError("widget props must be a JSON object")
    events = {}
    for option, handler in actions.items():
        action = option.removeprefix("on_")
        if not (
            option.startswith("on_")
            and EVENT_NAME.fullmatch(action)
            and isinstance(handler, str)
            and EVENT_NAME.fullmatch(handler)
        ):
            raise TemplateSyntaxError("widget actions use on_<action>=<handler>")
        events[action] = handler
    try:
        props_json = json.dumps(props, allow_nan=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError, RecursionError) as exc:
        raise TemplateSyntaxError("widget props must be JSON-serializable") from exc
    if len(props_json) > 65_536:
        raise TemplateSyntaxError("widget props must fit within 64 KiB")
    return format_html(
        '<div id="{}" dj-key="{}" dj-hook="WidgetSpike" dj-hook-value-widget="{}" '
        'dj-hook-value-props="{}" dj-hook-value-events="{}">'
        '<div id="{}-mount" dj-update="ignore" dj-hook-target="mount"></div></div>',
        id,
        id,
        json.dumps(name),
        props_json,
        json.dumps(events),
        id,
    )
