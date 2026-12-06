"""Render an adapter-owned widget inside a djust LiveView."""

import json
from typing import Any

from django import template
from django.template import TemplateSyntaxError
from django.utils.html import format_html
from django.utils.safestring import SafeString

from djust.widgets import ACTION_NAME, MAX_PROPS_BYTES, WIDGET_ID, widget_assets

register = template.Library()
register.djust_childless = True  # type: ignore[attr-defined]


@register.simple_tag
def djust_widget(name: str, *, id: str, props: dict[str, Any], **actions: str) -> SafeString:
    """Declare a widget, its JSON props and its explicit on_<action> bindings."""
    assets, _ = widget_assets()
    if not isinstance(name, str) or name not in assets:
        raise TemplateSyntaxError("djust_widget requires a registered widget name")
    if not isinstance(id, str) or not WIDGET_ID.fullmatch(id):
        raise TemplateSyntaxError("djust_widget requires a stable HTML id")
    if not isinstance(props, dict):
        raise TemplateSyntaxError("djust_widget props must be a JSON object")
    events = {}
    for option, handler in actions.items():
        action = option.removeprefix("on_")
        if not (
            option.startswith("on_")
            and ACTION_NAME.fullmatch(action)
            and isinstance(handler, str)
            and ACTION_NAME.fullmatch(handler)
        ):
            raise TemplateSyntaxError("djust_widget actions use on_<action>=<handler>")
        events[action] = handler
    try:
        encoded = json.dumps(props, allow_nan=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError, RecursionError) as exc:
        raise TemplateSyntaxError("djust_widget props must be JSON-serializable") from exc
    if len(encoded) > MAX_PROPS_BYTES:
        raise TemplateSyntaxError("djust_widget props must fit within 64 KiB")
    return format_html(
        '<div id="{}" dj-key="{}" dj-hook="DjustWidget" dj-hook-value-widget="{}" '
        'dj-hook-value-props="{}" dj-hook-value-events="{}">'
        '<div id="{}-mount" dj-update="ignore" dj-hook-target="mount"></div></div>',
        id,
        id,
        json.dumps(name),
        encoded,
        json.dumps(events, sort_keys=True),
        id,
    )
