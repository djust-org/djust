"""Part of ``djust.components.templatetags.djust_components``."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from typing import Any
from typing import Iterator
from typing import Optional
from django.utils.safestring import SafeString
from collections.abc import Sequence
import calendar as _calendar
from djust.components.utils import component_id_attr as _cid
from djust.components.utils import _exact_str
from djust.components.utils import event_is_off as _off
from djust.components.templatetags._registry import _parse_kv_args
from djust.components.templatetags._registry import _resolve
from djust.components.utils import attr_text
from djust.components.utils import calendar_month
from django.utils.html import conditional_escape
import contextlib
from djust.components.utils import data_url_attr
import datetime
from django.utils.html import escape
from djust.components.utils import iso_day
import logging
from django.utils.safestring import mark_safe
from djust.components.templatetags._registry import register
from djust.components.utils import rich_html
from djust.components.utils import safe_css_color
from djust.components.utils import safe_url
from djust.components.utils import style_attrs
from djust.components.utils import style_value
from django import template
from djust.components._alias_deprecation import warn_alias
from djust.components.templatetags._core_helpers import (
    _ID_SCOPE,
    _from_bound_field,
    _render_id,
    _truthy_flag,
    field_aria_attrs,
)


@register.simple_tag
def combobox(
    name: Any = "",
    label: Any = "",
    value: Any = "",
    placeholder: Any = "Search…",
    options: Any = None,
    event: Any = "",
    search_event: Any = "",
    required: Any = False,
    error: Any = "",
    helper: Any = "",
    multiple: Any = False,
    selected: Any = None,
    describedby: Any = "",
    invalid: Any = False,
    field: Any = None,
    id: Any = "",
    allow_free_text: Any = False,
) -> SafeString:
    """Render a combobox (searchable select).

    Args:
        options: list of dicts {"value":..., "label":...}
        event: dj-change event when option selected
        search_event: dj-input event for the search text (the server filters
            the options); without one the client filters the given options
        multiple: when True, enables multi-select with tags
        selected: list of selected values for multi-select mode
        describedby: extra element ids for the input's ``aria-describedby``
        invalid: marks the input ``aria-invalid`` (an ``error`` does too)
        field: a Django BoundField; fills name, label, value, error, help text
            and required from it, and its ``auto_id`` (form prefix included)
            becomes the input's id
        id: the visible input's id; the listbox, error and help ids derive
            from it (default: ``<name>-input`` / ``<name>-listbox`` ...)
        allow_free_text: in single mode, typed text that matches no option
            is submitted as the value; otherwise it is discarded

    In single mode the selected option's value is submitted from a hidden
    input named ``name``; the visible text input is not submitted. The client
    bundle updates the hidden value when an option is picked.
    """
    if field is not None:
        filled = _from_bound_field(
            field,
            {
                "name": name,
                "label": label,
                "value": value,
                "error": error,
                "helper": helper,
                "required": required,
            },
        )
        name, label, value = filled["name"], filled["label"], filled["value"]
        error, helper, required = filled["error"], filled["helper"], filled["required"]
        auto_id = getattr(field, "auto_id", None)
        if not id and auto_id:
            id = auto_id
    if options is None:
        options = []
    if selected is None:
        selected = []
    if isinstance(required, str):
        required = required.lower() not in ("false", "0", "")
    if isinstance(multiple, str):
        multiple = multiple.lower() not in ("false", "0", "")

    a_name = escape(name)
    e_label = conditional_escape(label)
    e_value = escape(value)
    e_placeholder = escape(placeholder)
    e_event = escape(event or name)
    # Picking an option sends the field name as ``field`` (what
    # ``validate_field`` and other inputs' events carry) when this is a form
    # field or validates through ``validate_field``.
    field_attr = (
        f' dj-value-field="{a_name}"' if field is not None or str(event) == "validate_field" else ""
    )
    e_error = conditional_escape(error)
    e_helper = conditional_escape(helper)

    # Build a lookup for option labels
    opt_label_map = {}
    for opt in options:
        if isinstance(opt, dict):
            opt_label_map[str(opt.get("value", ""))] = str(opt.get("label", ""))
        else:
            opt_label_map[str(opt)] = str(opt)

    # Selected state is decided on the RAW text of both sides (#3927); escaping is for output only.
    selected_set = set(_exact_str(s) for s in selected) if multiple else set()

    # Ids: from ``id`` / the bound field's auto_id, else the legacy
    # name-derived ones.
    if id:
        input_id = escape(id)
        id_prefix = input_id
    else:
        input_id = f"{a_name}-input"
        id_prefix = a_name

    if multiple:
        # Multi-select mode
        # Tags for selected values
        tags_html = ""
        hidden_inputs_html = ""
        for sv in selected:
            e_sv = attr_text(sv)  # only in dj-value-value= / value= (#3904)
            sl = opt_label_map.get(str(sv), str(sv))
            e_sl = conditional_escape(sl)
            tags_html += (
                f'<span class="combobox-tag">'
                f'<span class="combobox-tag-label">{e_sl}</span>'
                f'<button class="combobox-tag-remove" dj-click="{e_event}" '
                f'dj-value-value="{e_sv}" type="button">&times;</button>'
                f"</span>"
            )
            hidden_inputs_html += f'<input type="hidden" name="{a_name}[]" value="{e_sv}">'

        tags_container = f'<div class="combobox-tags">{tags_html}</div>' if selected else ""

        # Options with selected state
        options_html = ""
        for n, opt in enumerate(options):
            if isinstance(opt, dict):
                raw_ov = opt.get("value", "")
                ol = conditional_escape(str(opt.get("label", "")))
            else:
                raw_ov = opt
                ol = conditional_escape(str(opt))
            av = attr_text(raw_ov)
            sel_cls = " combobox-option-selected" if _exact_str(raw_ov) in selected_set else ""
            aria_sel = "true" if sel_cls else "false"
            options_html += (
                f'<div class="combobox-option{sel_cls}" id="{id_prefix}-option-{n}" role="option" '
                f'aria-selected="{aria_sel}" '
                f'dj-click="{e_event}" dj-value-value="{av}"{field_attr}>{ol}</div>'
            )
    else:
        # Single-select mode (existing behavior)
        tags_container = ""
        hidden_inputs_html = ""

        options_html = ""
        # Each option has a stable id for the input's aria-activedescendant
        # (the client moves it with the arrow keys).
        for n, opt in enumerate(options):
            if isinstance(opt, dict):
                raw_ov = opt.get("value", "")
                ol = conditional_escape(str(opt.get("label", "")))
            else:
                raw_ov = opt
                ol = conditional_escape(str(opt))
            av = attr_text(raw_ov)
            is_sel = _exact_str(raw_ov) == _exact_str(value)
            sel = " combobox-option-selected" if is_sel else ""
            options_html += (
                f'<div class="combobox-option{sel}" id="{id_prefix}-option-{n}" role="option" '
                f'aria-selected="{"true" if is_sel else "false"}" '
                f'dj-click="{e_event}" dj-value-value="{av}"{field_attr}>{ol}</div>'
            )

    label_html = f'<label class="form-label" for="{input_id}">{e_label}</label>' if label else ""
    error_html = (
        f'<span class="form-error-message" id="{id_prefix}-error">{e_error}</span>' if error else ""
    )
    helper_html = (
        f'<span class="form-helper" id="{id_prefix}-helper">{e_helper}</span>' if helper else ""
    )
    # the text of the prefix: field_aria_attrs escapes the ids it joins, once (#4009)
    aria = field_aria_attrs(str(id or name), error, helper, describedby, invalid)
    req = " required" if required else ""
    free_text_attr = " data-allow-free-text" if _truthy_flag(allow_free_text) else ""
    if search_event:
        search_attr = f' dj-input="{escape(search_event)}"'
        filter_attr = ""
    else:
        search_attr = ""
        filter_attr = ' data-filter="client"'
    if not multiple:
        hidden_inputs_html = (
            f'<input type="hidden" class="combobox-value" id="{id_prefix}-value" '
            f'name="{a_name}" value="{e_value}">'
        )

    if not multiple:
        current_label = e_value
        for opt in options:
            if isinstance(opt, dict) and _exact_str(opt.get("value", "")) == _exact_str(value):
                current_label = attr_text(opt.get("label", value))  # only in value= (#3904)
                break
        input_value = current_label
    else:
        input_value = e_value

    return mark_safe(
        f'<div class="form-group">'
        f"{label_html}"
        f'<div class="combobox" id="{id_prefix}-combobox"{free_text_attr}{filter_attr}>'
        f"{tags_container}"
        f"{hidden_inputs_html}"
        # The visible input has no name: the form submits the hidden value.
        f'<input class="combobox-input form-input" type="text" id="{input_id}" '
        f'placeholder="{e_placeholder}" value="{input_value}" '
        f'role="combobox" aria-autocomplete="list" aria-expanded="false" '
        f'aria-controls="{id_prefix}-listbox"{aria}{search_attr} '
        f'autocomplete="off"{req}>'
        # Keeping focus in the input while an option is pressed, closing the
        # list after the pick and recording the picked value are the client
        # bundle's delegated ``.combobox`` behaviour (no inline handler).
        f'<div class="combobox-dropdown" id="{id_prefix}-listbox" role="listbox">{options_html}</div>'
        f"</div>"
        f"{error_html}{helper_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 34. Popover
# ---------------------------------------------------------------------------


@register.tag("popover")
def do_popover(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endpopover",))
    parser.delete_first_token()
    return PopoverNode(nodelist, kwargs)


def render_popover(kw: Any, content: Any) -> SafeString:
    """Markup for ``{% popover %}``, shared by the Django tag and the Rust handler.

    Opening, closing on an outside click and on Escape are the client
    bundle's delegated ``.popover-wrapper`` behaviour (no inline handler, so a
    strict CSP does not block it). Ids come only from ``id=``.
    """
    trigger = kw.get("trigger", "Click me")
    placement = kw.get("placement", "bottom")
    title = kw.get("title", "")
    uid = kw.get("id", "")

    e_trigger = conditional_escape(trigger)
    e_placement = attr_text(placement)
    id_attr = controls = content_id = ""
    if uid:
        e_uid = attr_text(uid)
        id_attr = f' id="{e_uid}"'
        controls = f' aria-controls="{e_uid}-content"'
        content_id = f' id="{e_uid}-content"'
    title_html = f'<div class="popover-title">{conditional_escape(title)}</div>' if title else ""
    return mark_safe(
        f'<div class="popover-wrapper"{id_attr}>'
        f'<button type="button" class="popover-trigger btn btn-outline btn-sm" '
        f'aria-expanded="false" aria-haspopup="dialog"{controls}>'
        f"{e_trigger}</button>"
        f'<div class="popover popover-{e_placement}" role="dialog"{content_id}>'
        f"{title_html}"
        f'<div class="popover-content">{content}</div>'
        f"</div>"
        f"</div>"
    )


class PopoverNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        return render_popover(kw, self.nodelist.render(context))


# ---------------------------------------------------------------------------
# 35. Rating / Stars
# ---------------------------------------------------------------------------


@register.simple_tag
def rating(
    value: Any = 0,
    max_stars: Any = 5,
    readonly: Any = False,
    event: Any = "set_rating",
    size: Any = "md",
    name: Any = "",
) -> SafeString:
    """Render a star rating component.

    The stars are ``<button type="button">``, so a rating inside a form does
    not submit it. ``name`` posts the current value with the form, from a
    hidden input named ``name``.
    """
    try:
        value = float(value)
        max_stars = int(max_stars)
    except (ValueError, TypeError):
        value = 0
        max_stars = 5
    if isinstance(readonly, str):
        readonly = readonly.lower() not in ("false", "0", "")

    e_event = attr_text(event)
    size_cls = f" rating-{attr_text(size)}" if size != "md" else ""
    parts = []

    for i in range(1, max_stars + 1):
        if i <= value:
            star_cls = "rating-star rating-star-full"
        elif i - 0.5 <= value:
            star_cls = "rating-star rating-star-half"
        else:
            star_cls = "rating-star rating-star-empty"

        if readonly:
            parts.append(f'<span class="{star_cls}">★</span>')
        else:
            parts.append(
                f'<button type="button" class="{star_cls}" dj-click="{e_event}" '
                f'dj-value-value="{i}" title="{i} star{"s" if i > 1 else ""}">★</button>'
            )

    hidden = ""
    if name:
        shown = int(value) if value == int(value) else value
        hidden = f'<input type="hidden" name="{attr_text(name)}" value="{attr_text(str(shown))}">'
    return mark_safe(f'<div class="rating{size_cls}">{hidden}{"".join(parts)}</div>')


# ---------------------------------------------------------------------------
# 36. Copy Button
# ---------------------------------------------------------------------------


@register.simple_tag
def copy_button(
    text: Any = "",
    label: Any = "Copy",
    copied_label: Any = "Copied!",
    variant: Any = "outline",
    size: Any = "sm",
) -> SafeString:
    """Render a copy-to-clipboard button."""
    e_text = attr_text(text)
    e_label = conditional_escape(label)
    e_copied = attr_text(copied_label)
    e_variant = attr_text(variant)
    e_size = attr_text(size)

    # dj-copy is the client bundle's delegated clipboard directive: no inline
    # handler, so a strict CSP does not block it.
    return mark_safe(
        f'<button type="button" class="btn btn-{e_variant} btn-{e_size} copy-btn" '
        f'dj-copy="{e_text}" dj-copy-feedback="{e_copied}">'
        f"{e_label}</button>"
    )


# ---------------------------------------------------------------------------
# 37. Kbd / Keyboard Shortcut
# ---------------------------------------------------------------------------


@register.simple_tag
def kbd(*keys: Any) -> SafeString:
    """Render keyboard shortcut keys.

    Usage: {% kbd "Ctrl" "K" %} → <kbd>Ctrl</kbd>+<kbd>K</kbd>
    """
    if not keys:
        return mark_safe("")
    parts = [f'<kbd class="kbd">{conditional_escape(k)}</kbd>' for k in keys]
    return mark_safe(
        '<span class="kbd-group">' + '<span class="kbd-sep">+</span>'.join(parts) + "</span>"
    )


# ---------------------------------------------------------------------------
# 38. Collapsible
# ---------------------------------------------------------------------------


@register.tag("collapsible")
def do_collapsible(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endcollapsible",))
    parser.delete_first_token()
    return CollapsibleNode(nodelist, kwargs)


def render_collapsible(kw: Any, content: Any) -> SafeString:
    """Markup for ``{% collapsible %}``, shared by the Django tag and the Rust handler.

    The client bundle toggles ``collapsible-open`` and ``aria-expanded`` on a
    trigger click (no inline handler); ``event=`` still reaches the server.
    """
    trigger = kw.get("trigger", "Toggle")
    open_ = kw.get("open", False)
    if isinstance(open_, str):
        open_ = open_.lower() not in ("false", "0", "")
    event = kw.get("event", "toggle_collapsible")
    uid = kw.get("id", "")
    id_attr = f' id="{attr_text(uid)}"' if uid else ""
    component_id = kw.get("component_id", "")
    cid_attr = f' data-component-id="{attr_text(component_id)}"' if component_id else ""
    open_cls = " collapsible-open" if open_ else ""
    return mark_safe(
        f'<div class="collapsible{open_cls}"{id_attr}>'
        f'<button type="button" class="collapsible-trigger" '
        f'aria-expanded="{"true" if open_ else "false"}" '
        f'dj-click="{attr_text(event)}"{cid_attr}>'
        f'<span class="collapsible-label">{conditional_escape(trigger)}</span>'
        f'<span class="collapsible-icon" aria-hidden="true">▾</span>'
        f"</button>"
        f'<div class="collapsible-content">{content}</div>'
        f"</div>"
    )


class CollapsibleNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        return render_collapsible(kw, self.nodelist.render(context))


# ---------------------------------------------------------------------------
# 39. Sheet / Drawer
# ---------------------------------------------------------------------------


@register.tag("sheet")
def do_sheet(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endsheet",))
    parser.delete_first_token()
    return SheetNode(nodelist, kwargs)


class SheetNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        open_ = kw.get("is_open", kw.get("open", False))
        if isinstance(open_, str):
            open_ = open_.lower() not in ("false", "0", "")
        side = kw.get("side", "right")
        title = kw.get("title", "")
        close_event = kw.get("close_event", "close_sheet")

        e_side = escape(side)
        e_title = conditional_escape(title)
        e_close = escape(close_event)
        open_attr = ' data-open="true"' if open_ else ""
        content = self.nodelist.render(context)
        component_id = kw.get("component_id", "")
        cid_attr = f' data-component-id="{escape(component_id)}"' if component_id else ""

        # ``close_event=None`` (or ``False``, ``""``) is the off state (#4134): no × and no
        # overlay click.
        closable = not _off(close_event)
        close_btn = (
            f'<button class="sheet-close" dj-click="{e_close}"{cid_attr}>&times;</button>'
            if closable
            else ""
        )
        title_html = (
            f'<div class="sheet-header"><h3 class="sheet-title">{e_title}</h3>{close_btn}</div>'
            if title
            else f'<div class="sheet-header-close">{close_btn}</div>'
            if closable
            else ""
        )
        overlay_click = f' dj-click="{e_close}"{cid_attr}' if closable else ""

        return mark_safe(
            f'<div class="sheet-overlay"{overlay_click}{open_attr}></div>'
            f'<div class="sheet sheet-{e_side}"{open_attr}>'
            f"{title_html}"
            f'<div class="sheet-body">{content}</div>'
            f"</div>"
        )


# ---------------------------------------------------------------------------
# 40. Notification Center
# ---------------------------------------------------------------------------


@register.simple_tag
def notification_center(
    notifications: Any = None,
    unread_count: Any = 0,
    open_event: Any = "toggle_notifications",
    mark_read_event: Any = "mark_notification_read",
    clear_event: Any = "clear_notifications",
    is_open: Any = False,
    component_id: Any = "",
) -> SafeString:
    """Render a notification bell with dropdown list.

    ``is_open`` shows the dropdown; a declared ``NotificationCenter`` answers the
    bell's ``open_event`` (``component_id`` names which one, #4134).
    """
    if notifications is None:
        notifications = []
    try:
        unread_count = int(unread_count)
    except (ValueError, TypeError):
        unread_count = 0

    e_open = attr_text(open_event)
    e_clear = attr_text(clear_event)
    e_read = attr_text(mark_read_event)

    badge_html = f'<span class="notif-badge">{unread_count}</span>' if unread_count > 0 else ""

    items_html = ""
    for n in notifications:
        if not isinstance(n, dict):
            continue
        nid = attr_text(n.get("id", ""))  # only in dj-value-value= (#3904)
        msg = conditional_escape(str(n.get("message", n.get("msg", ""))))
        time_ = conditional_escape(str(n.get("time", "")))
        unread = n.get("unread", False)
        unread_cls = " notif-item-unread" if unread else ""
        time_html = f'<span class="notif-item-time">{time_}</span>' if time_ else ""
        items_html += (
            f'<div class="notif-item{unread_cls}" '
            f'dj-click="{e_read}" dj-value-value="{nid}">'
            f'<div class="notif-item-msg">{msg}</div>'
            f"{time_html}"
            f"</div>"
        )

    if not items_html:
        items_html = '<div class="notif-empty">No notifications</div>'

    footer_html = (
        f'<div class="notif-footer">'
        f'<button class="btn btn-ghost btn-sm" dj-click="{e_clear}">Clear all</button>'
        f"</div>"
        if notifications
        else ""
    )

    open_cls = " notif-center--open" if is_open else ""
    return mark_safe(
        f'<div class="notif-center{open_cls}">'
        f'<button class="notif-trigger" dj-click="{e_open}"{_cid(component_id)}>'
        f'<span class="notif-bell">&#128276;</span>'
        f"{badge_html}"
        f"</button>"
        f'<div class="notif-dropdown">'
        f'<div class="notif-header"><span class="notif-title">Notifications</span></div>'
        f'<div class="notif-list">{items_html}</div>'
        f"{footer_html}"
        f"</div>"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 41. Gauge / Donut Chart
# ---------------------------------------------------------------------------


@register.simple_tag
def gauge(
    value: Any = 0,
    max_value: Any = 100,
    label: Any = "",
    color: Any = "primary",
    size: Any = "md",
    show_value: Any = True,
) -> SafeString:
    """Render an SVG donut/gauge chart."""
    try:
        value = float(value)
        max_value = float(max_value) or 100
    except (ValueError, TypeError):
        value = 0
        max_value = 100
    if isinstance(show_value, str):
        show_value = show_value.lower() not in ("false", "0", "")

    pct = min(max(value / max_value, 0), 1)
    sizes = {"sm": 64, "md": 96, "lg": 128}
    px = sizes.get(str(size), 96)
    r = (px - 12) / 2
    circ = 2 * 3.14159 * r
    dash = pct * circ
    gap = circ - dash
    cx = cy = px / 2

    e_color = attr_text(color)
    e_label = conditional_escape(label)
    display_val = f"{int(pct * 100)}%"
    val_html = (
        f'<text x="{cx}" y="{cy + 5}" text-anchor="middle" '
        f'class="gauge-value-text" font-size="{px * 0.18:.0f}">{display_val}</text>'
        if show_value
        else ""
    )
    label_html = f'<div class="gauge-label">{e_label}</div>' if e_label else ""

    return mark_safe(
        # The box's size is a class (`gauge--sm` / `--md` / `--lg`), not an inline
        # `style`, which a strict `style-src` refuses (#3979).
        f'<div class="gauge gauge-{e_color} gauge--{str(size) if str(size) in sizes else "md"}">'
        f'<svg width="{px}" height="{px}" viewBox="0 0 {px} {px}">'
        f'<circle cx="{cx}" cy="{cy}" r="{r:.1f}" class="gauge-track" '
        f'stroke-width="8" fill="none"/>'
        f'<circle cx="{cx}" cy="{cy}" r="{r:.1f}" class="gauge-fill gauge-fill-{e_color}" '
        f'stroke-width="8" fill="none" '
        f'stroke-dasharray="{dash:.1f} {gap:.1f}" '
        f'stroke-linecap="round" transform="rotate(-90 {cx} {cy})"/>'
        f"{val_html}"
        f"</svg>"
        f"{label_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 42. Image Carousel
# ---------------------------------------------------------------------------


@register.simple_tag
def carousel(
    images: Any = None,
    active: Any = 0,
    prev_event: Any = "carousel_prev",
    next_event: Any = "carousel_next",
    go_event: Any = "carousel_go",
    component_id: Any = "",
) -> SafeString:
    """Render an image carousel / slideshow."""
    if images is None:
        images = []
    try:
        active = int(active)
    except (ValueError, TypeError):
        active = 0

    if not images:
        return mark_safe('<div class="carousel carousel-empty"></div>')

    e_prev = attr_text(prev_event)
    e_next = attr_text(next_event)
    e_go = attr_text(go_event)
    cid_attr = f' data-component-id="{attr_text(component_id)}"' if component_id else ""

    slides = ""
    dots = ""
    for i, img in enumerate(images):
        if isinstance(img, dict):
            src = data_url_attr(img.get("src", img.get("url", "")), image=True)
            alt = attr_text(img.get("alt", f"Slide {i + 1}"))  # only in alt=
            caption = img.get("caption", "")
        else:
            src = data_url_attr(img, image=True)
            alt = f"Slide {i + 1}"
            caption = ""

        active_cls = " carousel-slide-active" if i == active else ""
        caption_html = (
            f'<div class="carousel-caption">{conditional_escape(caption)}</div>' if caption else ""
        )
        slides += (
            f'<div class="carousel-slide{active_cls}">'
            f'<img src="{src}" alt="{alt}" class="carousel-img">'
            f"{caption_html}"
            f"</div>"
        )
        dot_cls = " carousel-dot-active" if i == active else ""
        dots += (
            f'<button class="carousel-dot{dot_cls}" '
            f'dj-click="{e_go}" dj-value-value="{i}"{cid_attr}></button>'
        )

    total = len(images)
    counter_html = (
        f'<div class="carousel-counter">{active + 1} / {total}</div>' if total > 1 else ""
    )

    return mark_safe(
        f'<div class="carousel">'
        f'<div class="carousel-track">{slides}</div>'
        f'<button class="carousel-btn carousel-btn-prev" dj-click="{e_prev}"{cid_attr}>&#8249;</button>'
        f'<button class="carousel-btn carousel-btn-next" dj-click="{e_next}"{cid_attr}>&#8250;</button>'
        f'<div class="carousel-dots">{dots}</div>'
        f"{counter_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 43. Tree View
# ---------------------------------------------------------------------------


@register.simple_tag
def tree_view(
    nodes: Any = None,
    expand_event: Any = "tree_expand",
    select_event: Any = "tree_select",
    selected: Any = "",
    expanded: Any = None,
    component_id: Any = "",
) -> SafeString:
    """Render an expandable tree view.

    Args:
        nodes: list of dicts:
            {"id": "n1", "label": "Root", "expanded": True,
             "children": [{"id": "n1a", "label": "Child"}]}
        expand_event: dj-click event fired with node id when expanding; a declared
            ``TreeView`` answers the default (#4134)
        select_event: dj-click event fired with node id when selected
        selected: currently selected node id
        expanded: the ids of the expanded nodes (``tree.expanded`` of a declared
            ``TreeView``). Given, it decides which nodes are open and each node's own
            ``"expanded"`` is not read; left out, the nodes' ``"expanded"`` keys do.
        component_id: the ``TreeView`` the toggles drive, when a view declares two
    """
    if nodes is None:
        return mark_safe('<div class="tree"></div>')

    e_expand = attr_text(expand_event)
    e_select = attr_text(select_event)
    # Only the expand toggles carry it: the labels send the application's ``select_event``.
    cid_attr = _cid(component_id)
    open_ids = (
        {str(i) for i in expanded} if isinstance(expanded, (list, tuple, set, frozenset)) else None
    )

    def render_node(node: Any, depth: Any = 0) -> Any:
        if not isinstance(node, dict):
            return ""
        nid = attr_text(node.get("id", ""))  # only in dj-value-value= (#3904)
        label = conditional_escape(str(node.get("label", "")))
        children = node.get("children", [])
        if open_ids is None:
            is_open = node.get("expanded", False)
        else:
            is_open = str(node.get("id", "")) in open_ids
        has_children = bool(children)

        sel_cls = " tree-node-selected" if str(node.get("id", "")) == str(selected) else ""
        exp_cls = " tree-node-expanded" if is_open else ""
        has_cls = " tree-node-has-children" if has_children else " tree-node-leaf"
        indent = depth * 1.25

        toggle_icon = "▾" if is_open else "▸"
        toggle_html = (
            f'<button class="tree-toggle" dj-click="{e_expand}" dj-value-value="{nid}"{cid_attr}>'
            f"{toggle_icon}</button>"
            if has_children
            else '<span class="tree-toggle-placeholder"></span>'
        )

        children_html = ""
        if has_children and is_open:
            children_html = (
                '<div class="tree-children">'
                + "".join(render_node(c, depth + 1) for c in children)
                + "</div>"
            )

        return (
            f'<div class="tree-node{sel_cls}{exp_cls}{has_cls}"'
            f"{style_attrs(padding_left=f'{indent}rem')}>"
            f'<div class="tree-node-row">'
            f"{toggle_html}"
            f'<button class="tree-node-label" dj-click="{e_select}" dj-value-value="{nid}">'
            f"{label}</button>"
            f"</div>"
            f"{children_html}"
            f"</div>"
        )

    html = "".join(render_node(n) for n in nodes)
    return mark_safe(f'<div class="tree">{html}</div>')


# ---------------------------------------------------------------------------
# 44. Color Picker (swatches + hex input)
# ---------------------------------------------------------------------------


@register.simple_tag
def color_picker(
    name: Any = "", value: Any = "#3B82F6", event: Any = "", label: Any = "", swatches: Any = None
) -> SafeString:
    """Render a color picker with preset swatches and a hex input."""
    if swatches is None:
        swatches = [
            "#EF4444",
            "#F97316",
            "#EAB308",
            "#22C55E",
            "#3B82F6",
            "#8B5CF6",
            "#EC4899",
            "#6B7280",
        ]
    e_name = attr_text(name)
    e_value = attr_text(value)
    e_event = attr_text(event or name)
    e_label = conditional_escape(label)

    label_html = f'<label class="form-label">{e_label}</label>' if label else ""

    swatch_html = ""
    for sw in swatches:
        e_sw = attr_text(safe_css_color(sw, "transparent"))
        active_cls = " color-swatch-active" if sw == value else ""
        swatch_html += (
            f'<button class="color-swatch{active_cls}"'
            f"{style_attrs(background_color=style_value('background-color', sw) or 'transparent', css='background:{}')}"
            f' title="{e_sw}" '
            f'dj-click="{e_event}" dj-value-value="{e_sw}"></button>'
        )

    return mark_safe(
        f'<div class="form-group">'
        f"{label_html}"
        f'<div class="color-picker">'
        f'<div class="color-preview"{style_attrs(background_color=style_value("background-color", value) or "transparent", css="background:{}")}></div>'
        f'<div class="color-swatches">{swatch_html}</div>'
        f'<input class="color-hex-input form-input" type="text" '
        f'name="{e_name}" value="{e_value}" placeholder="#000000" '
        f'maxlength="7" dj-input="{e_event}">'
        f"</div>"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 45. Command Palette
# ---------------------------------------------------------------------------


@register.tag("command_palette")
def do_command_palette(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endcommand_palette",))
    parser.delete_first_token()
    return CommandPaletteNode(nodelist, kwargs)


class CommandPaletteNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        open_ = kw.get("is_open", kw.get("open", False))
        if isinstance(open_, str):
            open_ = open_.lower() not in ("false", "0", "")
        search_event = kw.get("search_event", "palette_search")
        close_event = kw.get("close_event", "close_palette")
        placeholder = kw.get("placeholder", "Search commands…")

        e_search = escape(search_event)
        e_close = escape(close_event)
        e_placeholder = escape(placeholder)
        open_attr = ' data-open="true"' if open_ else ""
        content = self.nodelist.render(context)
        # ``component_id=`` names which ``CommandPalette`` the close controls drive
        # (#4134); the search input sends the application's own event, so it has none.
        cid_attr = _cid(kw.get("component_id"))
        # ``close_event=None`` (or ``False``, ``""``) is the off state (#4134).
        closable = not _off(close_event)
        overlay_click = f' dj-click="{e_close}"{cid_attr}' if closable else ""
        close_btn = (
            f'<button class="palette-close" dj-click="{e_close}"{cid_attr}>Esc</button>'
            if closable
            else ""
        )

        return mark_safe(
            f'<div class="palette-overlay"{overlay_click}{open_attr}></div>'
            f'<div class="palette"{open_attr}>'
            f'<div class="palette-search">'
            f'<span class="palette-search-icon">⌕</span>'
            f'<input class="palette-input" type="text" placeholder="{e_placeholder}" '
            f'dj-input="{e_search}" autofocus>'
            f"{close_btn}"
            f"</div>"
            f'<div class="palette-results">{content}</div>'
            f"</div>"
        )


@register.simple_tag
def palette_item(
    label: Any = "", shortcut: Any = "", description: Any = "", event: Any = "", icon: Any = ""
) -> SafeString:
    """Render a single command palette result item."""
    e_label = conditional_escape(label)
    e_event = attr_text(event)
    e_desc = conditional_escape(description)
    e_icon = conditional_escape(icon)

    icon_html = f'<span class="palette-item-icon">{e_icon}</span>' if icon else ""
    shortcut_html = f'<kbd class="kbd">{conditional_escape(shortcut)}</kbd>' if shortcut else ""
    desc_html = f'<span class="palette-item-desc">{e_desc}</span>' if description else ""

    return mark_safe(
        f'<div class="palette-item" dj-click="{e_event}">'
        f"{icon_html}"
        f'<div class="palette-item-body">'
        f'<span class="palette-item-label">{e_label}</span>'
        f"{desc_html}"
        f"</div>"
        f"{shortcut_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 46. Context Menu
# ---------------------------------------------------------------------------


@register.tag("context_menu")
def do_context_menu(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endcontext_menu",))
    parser.delete_first_token()
    return ContextMenuNode(nodelist, kwargs)


def render_context_menu(kw: Any, content: Any) -> SafeString:
    """Markup for ``{% context_menu %}``, shared by the Django tag and the Rust handler.

    The client bundle opens the menu at the pointer on ``contextmenu`` and
    closes it on the next click or Escape (no inline handler).
    """
    label = kw.get("label", "Right-click area")
    uid = kw.get("id", "")
    id_attr = f' id="{attr_text(uid)}"' if uid else ""
    return mark_safe(
        f'<div class="ctx-wrapper"{id_attr}>'
        f'<div class="ctx-trigger">{conditional_escape(label)}</div>'
        f'<div class="ctx-menu" role="menu">{content}</div>'
        f"</div>"
    )


class ContextMenuNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        return render_context_menu(kw, self.nodelist.render(context))


@register.simple_tag
def context_menu_item(
    label: Any = "", event: Any = "", icon: Any = "", danger: Any = False, divider: Any = False
) -> SafeString:
    """Render a context menu item."""
    if divider:
        return mark_safe('<div class="ctx-divider"></div>')

    e_label = conditional_escape(label)
    e_event = attr_text(event)
    e_icon = conditional_escape(icon)
    danger_cls = " ctx-item-danger" if danger else ""
    icon_html = f'<span class="ctx-item-icon">{e_icon}</span>' if icon else ""

    return mark_safe(
        f'<div class="ctx-item{danger_cls}" role="menuitem" dj-click="{e_event}">'
        f"{icon_html}{e_label}"
        f"</div>"
    )


# ===========================================================================
# TIER 3 REMAINING — v1.3 COMPONENTS
# ===========================================================================

# ---------------------------------------------------------------------------
# 47. Date Picker (server-rendered calendar)
# ---------------------------------------------------------------------------


@register.simple_tag
def date_picker(
    year: Any = None,
    month: Any = None,
    selected: Any = "",
    prev_event: Any = "date_prev_month",
    next_event: Any = "date_next_month",
    select_event: Any = "date_select",
    name: Any = "date",
    label: Any = "",
    required: Any = False,
    error: Any = "",
    helper: Any = "",
    is_range: Any = False,
    range_start: Any = "",
    range_end: Any = "",
    component_id: Any = "",
    **kwargs: Any,
) -> SafeString:
    """Render a server-driven calendar date picker.

    The server owns year/month navigation state. On each prev/next click,
    the view re-renders the calendar for the new month.

    Args:
        is_range: when True, enables date range selection mode.
        range_start: start date of the range (YYYY-MM-DD).
        range_end: end date of the range (YYYY-MM-DD).
        component_id: the ``DatePicker`` the previous / next buttons drive, when a view
            declares two (#4134). A declared ``DatePicker`` answers the default
            ``prev_event`` / ``next_event``; ``select_event`` is the application's.

    Deprecated aliases (still accepted, removed no earlier than 3.0.0):
        range → is_range
    """
    # Deprecated to 3.0 (#4207): accept 'range' kwarg
    if "range" in kwargs:
        warn_alias("{% date_picker %}", "range", "is_range")
        is_range = kwargs.pop("range")

    if isinstance(is_range, str):
        is_range = is_range.lower() not in ("false", "0", "")

    # The days are compared as ``YYYY-MM-DD``, so a date object is written that way.
    selected, range_start, range_end = map(iso_day, (selected, range_start, range_end))

    today = datetime.date.today()
    # Each defaulted on its own, as ``DatePicker`` steps from them (#4134).
    year, month = calendar_month(year, month, today)
    today_str = today.strftime("%Y-%m-%d")

    e_prev = attr_text(prev_event)
    e_next = attr_text(next_event)
    e_select = attr_text(select_event)
    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_selected = conditional_escape(selected)
    a_selected = attr_text(selected)
    e_error = conditional_escape(error)
    e_helper = conditional_escape(helper)
    e_range_start = conditional_escape(range_start)
    a_range_start = attr_text(range_start)
    e_range_end = conditional_escape(range_end)
    a_range_end = attr_text(range_end)

    if isinstance(required, str):
        required = required.lower() not in ("false", "0", "")

    month_name = _calendar.month_name[month]
    weekdays = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]

    # Build day grid
    cal = _calendar.monthcalendar(year, month)
    header_cells = "".join(f'<div class="dp-weekday">{d}</div>' for d in weekdays)

    day_cells = ""
    for week in cal:
        for day in week:
            if day == 0:
                day_cells += '<div class="dp-day dp-day-empty"></div>'
            else:
                date_str = f"{year}-{month:02d}-{day:02d}"
                cls = "dp-day"
                if date_str == today_str:
                    cls += " dp-day-today"
                if is_range:
                    if range_start and date_str == range_start:
                        cls += " dp-day-range-start"
                    if range_end and date_str == range_end:
                        cls += " dp-day-range-end"
                    if range_start and range_end and range_start < date_str < range_end:
                        cls += " dp-day-in-range"
                else:
                    if date_str == selected:
                        cls += " dp-day-selected"
                day_cells += (
                    f'<button class="{cls}" dj-click="{e_select}" '
                    f'dj-value-value="{date_str}">{day}</button>'
                )

    label_html = f'<label class="form-label">{e_label}</label>' if label else ""
    required_html = ' <span class="form-required">*</span>' if required else ""
    error_html = f'<span class="form-error-message">{e_error}</span>' if error else ""
    helper_html = f'<span class="form-helper">{e_helper}</span>' if helper else ""

    if is_range:
        if range_start and range_end:
            selected_html = (
                f'<div class="dp-selected-value">{e_range_start} &ndash; {e_range_end}</div>'
            )
        elif range_start:
            selected_html = f'<div class="dp-selected-value">{e_range_start} &ndash; ...</div>'
        else:
            selected_html = ""
        hidden_html = (
            f'<input type="hidden" name="{e_name}_start" value="{a_range_start}">'
            f'<input type="hidden" name="{e_name}_end" value="{a_range_end}">'
        )
    else:
        selected_html = f'<div class="dp-selected-value">{e_selected}</div>' if selected else ""
        hidden_html = f'<input type="hidden" name="{e_name}" value="{a_selected}">'

    return mark_safe(
        f'<div class="form-group">'
        f"{label_html}{required_html}"
        f'<div class="date-picker">'
        f'<div class="dp-header">'
        f'<button class="dp-nav-btn" dj-click="{e_prev}"{_cid(component_id)} '
        f'title="Previous month">&#8249;</button>'
        f'<span class="dp-month-label">{month_name} {year}</span>'
        f'<button class="dp-nav-btn" dj-click="{e_next}"{_cid(component_id)} '
        f'title="Next month">&#8250;</button>'
        f"</div>"
        f'<div class="dp-grid">'
        f"{header_cells}"
        f"{day_cells}"
        f"</div>"
        f"{hidden_html}"
        f"{selected_html}"
        f"</div>"
        f"{error_html}{helper_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 48. File Dropzone
# ---------------------------------------------------------------------------


@register.simple_tag
def file_dropzone(
    name: Any = "file",
    label: Any = "",
    accept: Any = "",
    multiple: Any = False,
    max_size_mb: Any = 10,
    event: Any = "file_selected",
    helper: Any = "",
) -> SafeString:
    """Render a drag-and-drop file upload zone."""
    if isinstance(multiple, str):
        multiple = multiple.lower() not in ("false", "0", "")

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_accept = conditional_escape(accept)
    a_accept = attr_text(accept)
    e_helper = conditional_escape(helper)
    e_max = conditional_escape(str(max_size_mb))

    multiple_attr = " multiple" if multiple else ""
    accept_attr = f' accept="{a_accept}"' if accept else ""
    label_html = f'<label class="form-label">{e_label}</label>' if label else ""
    helper_html = f'<span class="form-helper">{e_helper}</span>' if helper else ""

    js_id = f"dz-{e_name}"

    return mark_safe(
        f"{label_html}"
        # Drag-over styling, dropping files into the input and the file count
        # are the client bundle's delegated ``.dropzone`` behaviour.
        f'<div class="dropzone" id="{js_id}">'
        f'<input type="file" name="{e_name}" class="dropzone-input"{accept_attr}{multiple_attr}>'
        f'<div class="dz-icon">&#128196;</div>'
        f'<div class="dz-text">Drag files here or <span class="dz-browse">browse</span></div>'
        f'<div class="dz-hint">Max {e_max} MB{(", accepts " + e_accept) if accept else ""}</div>'
        f'<div class="dz-file-count" aria-live="polite"></div>'
        f"</div>"
        f"{helper_html}"
    )


# ---------------------------------------------------------------------------
# 49. Split Pane
# ---------------------------------------------------------------------------


@register.tag("split_pane")
def do_split_pane(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    # parse two children: {% pane %}...{% endpane %}{% pane %}...{% endpane %}
    pane1 = parser.parse(("pane",))
    parser.delete_first_token()  # consume {% pane %}
    pane2 = parser.parse(("endsplit_pane",))
    parser.delete_first_token()  # consume {% endsplit_pane %}
    return SplitPaneNode(pane1, pane2, kwargs)


class SplitPaneNode(template.Node):
    def __init__(self, pane1: Any, pane2: Any, kwargs: Any) -> None:
        self.pane1 = pane1
        self.pane2 = pane2
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        direction = kw.get("direction", "horizontal")
        initial = kw.get("initial", "50")
        uid = kw.get("id", "")
        id_attr = f' id="{attr_text(uid)}"' if uid else ""

        e_dir = attr_text(direction)

        content1 = self.pane1.render(context)
        content2 = self.pane2.render(context)

        size_prop = "width" if direction == "horizontal" else "height"
        # ``initial`` is a percentage number; anything else is the default half.
        pane1 = style_value(size_prop, f"{_exact_str(initial).strip()}%") or "50%"
        orientation = "vertical" if direction == "horizontal" else "horizontal"

        # Dragging the handle is the client bundle's delegated ``.sp-handle``
        # behaviour (pane 1 between 10% and 90%); no inline script.
        return mark_safe(
            f'<div class="split-pane split-pane-{e_dir}"{id_attr}>'
            f'<div class="sp-pane sp-pane-1"{style_attrs({size_prop: pane1})}>{content1}</div>'
            f'<div class="sp-handle sp-handle-{e_dir}" role="separator" '
            f'aria-orientation="{orientation}"></div>'
            f'<div class="sp-pane sp-pane-2"{style_attrs(flex="1")}>{content2}</div>'
            f"</div>"
        )


# ---------------------------------------------------------------------------
# 50. Table of Contents
# ---------------------------------------------------------------------------


@register.simple_tag
def table_of_contents(
    items: Any = None, title: Any = "Contents", active: Any = "", event: Any = ""
) -> SafeString:
    """Render a table of contents from a list of items.

    Args:
        items: list of dicts {"id": "section-1", "label": "Introduction", "level": 1}
        title: TOC heading
        active: currently active section id (highlight)
        event: dj-click event when an item is clicked (sends id as dj-value-value)
    """
    if not items:
        return mark_safe("")

    e_title = conditional_escape(title)
    e_event = attr_text(event) if event else ""

    def render_item(item: Any) -> Any:
        if not isinstance(item, dict):
            return ""
        iid = attr_text(item.get("id", ""))  # only in href="#..." / dj-value-value= (#3904)
        lbl = conditional_escape(str(item.get("label", "")))
        level = int(item.get("level", 1))
        indent = (level - 1) * 1.0
        active_cls = " toc-item-active" if str(item.get("id", "")) == active else ""
        event_attr = f' dj-click="{e_event}" dj-value-value="{iid}"' if e_event else ""
        return (
            f'<a href="#{iid}" class="toc-item toc-level-{level}{active_cls}"'
            f"{style_attrs(padding_left=f'{indent + 0.75}rem')}{event_attr}>{lbl}</a>"
        )

    items_html = "".join(render_item(i) for i in items)
    title_html = f'<div class="toc-title">{e_title}</div>' if title else ""

    return mark_safe(f'<nav class="toc">{title_html}<div class="toc-list">{items_html}</div></nav>')


# ---------------------------------------------------------------------------
# 51. Virtualized List (server-paginated "virtual" list)
# ---------------------------------------------------------------------------


@register.simple_tag
def virtual_list(
    items: Any = None,
    total: Any = 0,
    page: Any = 1,
    page_size: Any = 20,
    load_more_event: Any = "load_more",
    item_height: Any = 48,
) -> SafeString:
    """Render a paginated list optimised for large datasets.

    Renders one page of items in a scrollable container. A 'Load more'
    sentinel triggers the server to extend the list.
    """
    if items is None:
        items = []
    try:
        total = int(total)
        page = int(page)
        page_size = int(page_size)
        item_height = int(item_height)
    except (ValueError, TypeError):
        total = len(items)
        page = 1
        page_size = 20
        item_height = 48

    e_load = attr_text(load_more_event)
    has_more = (page * page_size) < total

    rows = ""
    for item in items:
        if isinstance(item, dict):
            label = conditional_escape(str(item.get("label", item.get("title", str(item)))))
            sub = conditional_escape(str(item.get("sub", item.get("subtitle", ""))))
            sub_html = f'<span class="vl-item-sub">{sub}</span>' if sub else ""
            rows += (
                f'<div class="vl-item"{style_attrs(height=f"{item_height}px")}>'
                f'<span class="vl-item-label">{label}</span>'
                f"{sub_html}"
                f"</div>"
            )
        else:
            rows += (
                f'<div class="vl-item"{style_attrs(height=f"{item_height}px")}>'
                f'<span class="vl-item-label">{conditional_escape(str(item))}</span>'
                f"</div>"
            )

    shown = min(len(items), page * page_size)
    load_more_html = (
        f'<div class="vl-load-more">'
        f'<button class="btn btn-ghost btn-sm" dj-click="{e_load}">'
        f"Load more ({total - shown} remaining)"
        f"</button>"
        f"</div>"
        if has_more
        else ""
    )

    return mark_safe(
        f'<div class="virtual-list">'
        f'<div class="vl-info">Showing {shown} of {total} items</div>'
        f'<div class="vl-scroll">'
        f"{rows}"
        f"{load_more_html}"
        f"</div>"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 52. Kanban Board
# ---------------------------------------------------------------------------


#: Theme colour names a kanban column's ``color`` may give, each a
#: ``kanban-col--<name>`` class in ``components.css`` (#4120).
KANBAN_COLUMN_COLORS = ("primary", "success", "warning", "destructive", "info", "muted")


_kanban_logger = logging.getLogger("djust.components")

#: Column ids already warned about containing whitespace (#4120).
_KANBAN_SPACED_IDS: set = set()


def _warn_spaced_column_id(column_id: Any) -> None:
    """A card's ``data-targets`` is a space-separated list of column ids, so an
    id with whitespace in it cannot be listed: warn once per id (#4120)."""
    text = _exact_str(column_id)
    if text.split() == [text] or not text.strip() or text in _KANBAN_SPACED_IDS:
        return
    _KANBAN_SPACED_IDS.add(text)
    _kanban_logger.warning(
        "kanban_board column id %r contains whitespace, so a card's targets cannot name it "
        "(data-targets is space-separated). Use an id without spaces.",
        text,
    )


def _kanban_targets(targets: Any) -> Optional[list]:
    """A card's ``targets`` as a list of column ids, or None for "any column".

    A collection or iterator (list, tuple, set, generator, ...) is a list of
    ids, a set sorted so the markup is stable; anything else, a string
    included, is one id. Each id is read as its exact text (``_exact_str``),
    so a marked-safe, lazy or other text-like value renders like the plain
    string (and a lazy string is not split into its characters)."""
    if targets is None:
        return None
    if isinstance(targets, (AbstractSet, Iterator)) or (
        isinstance(targets, Sequence) and not isinstance(targets, (str, bytes))
    ):
        items = sorted(targets, key=_exact_str) if isinstance(targets, AbstractSet) else targets
        ids = [_exact_str(t) for t in items]
    else:
        ids = [_exact_str(targets)]
    for target in ids:
        _warn_spaced_column_id(target)
    return ids


#: Whether ``{% kanban_board add_col_event=... %}`` has warned in this process (#4134).
_ADD_COL_EVENT_WARNED = False


def _warn_add_col_event() -> None:
    """One ``DeprecationWarning`` per process for ``add_col_event`` (#4134)."""
    global _ADD_COL_EVENT_WARNED
    if _ADD_COL_EVENT_WARNED:
        return
    _ADD_COL_EVENT_WARNED = True
    from djust._deprecation import warn_deprecated

    warn_deprecated(
        "{% kanban_board %}'s add_col_event (it has never drawn a control)",
        since="2.0",
        removed_in="3.0.0",
        instead=(
            'nothing: leave add_col_event out, and draw your own "Add column" control '
            "that sends your view's event"
        ),
        stacklevel=4,
    )


@register.simple_tag
def kanban_board(
    columns: Any = None,
    move_event: Any = "kanban_move",
    add_card_event: Any = "kanban_add_card",
    add_col_event: Any = None,
) -> SafeString:
    """Render a Kanban board.

    Args:
        columns: list of dicts:
            {"id": "todo", "title": "To Do", "color": "success",
             "cards": [{"id": "c1", "title": "Task A", "label": "bug", "href": "/tasks/1/",
                        "targets": ["doing", "done"]}]}
            A column's ``color`` is a theme name (``primary``, ``success``,
            ``warning``, ``destructive``, ``info``, ``muted``), written as the
            class ``kanban-col--<name>`` (no ``style`` attribute, so a strict
            CSP ``style-src-attr 'none'`` keeps it), or any CSS colour, written
            as ``data-dj-style-border-top-color`` and applied by the client
            (allowed by such a CSP too, #3979). No ``color`` means
            no colour of the column's own (#4120). A card's ``href`` makes its
            title a link. A card's ``targets`` lists the column ids it may move
            to (``data-targets``): the client offers a drop and a keyboard move
            only there. Without it any column is offered. The server still
            decides: ``targets`` is guidance, not authorization.
        move_event: event fired on drag-drop with JSON payload {card_id, from_col, to_col}
        add_card_event: event fired when adding a card, passes column id.
            ``None`` (or ``""``) leaves the "+ Add card" button out.
        add_col_event: deprecated, and never used: the board has never drawn an
            "Add column" control. Passing it warns once per process.

            .. deprecated:: 2.0
               Removed no earlier than 3.0.0. Leave it out, and draw your own
               "Add column" control that sends your view's event.

    A card moves by mouse drag, or by keyboard: Tab to the card, Space picks
    it up, the arrow keys choose a column, Enter (or Space) drops it there and
    Escape cancels. Both send ``move_event``.

    The markup is the contract the client's drag and drop reads, documented
    in the components guide ("Kanban board markup"), so an application can
    write a compatible board by hand.
    """
    # Dragging and dropping is the client bundle's delegated ``.kanban``
    # behaviour (no inline handler): a drop sends ``data-move-event`` with
    # {card_id, from_col, to_col}.
    if add_col_event is not None:
        _warn_add_col_event()
    e_move = attr_text(move_event)
    if not columns:
        return mark_safe(f'<div class="kanban" data-move-event="{e_move}"></div>')

    e_add_card = attr_text(add_card_event) if add_card_event else ""

    # One visually hidden instruction per board, read before a card is picked
    # up; its id comes from the first column so two boards rarely share it.
    first = next((c for c in columns if isinstance(c, dict)), {})
    hint_id = "kanban-hint-" + attr_text(first.get("id", ""))

    cols_html = ""
    for col in columns:
        if not isinstance(col, dict):
            continue
        col_id = attr_text(col.get("id", ""))  # only in dj-key= / data-* (#3904)
        _warn_spaced_column_id(col.get("id", ""))
        col_title = conditional_escape(str(col.get("title", "")))
        # A theme name is a class (#4120); a custom CSS colour is a `data-dj-style-*` the
        # client applies, never a `style=` a strict CSP refuses (#3979).
        color = col.get("color")
        header_class = "kanban-col-header"
        header_style = ""
        if isinstance(color, str) and color in KANBAN_COLUMN_COLORS:
            header_class += " kanban-col--" + attr_text(color)
        elif color not in (None, ""):
            header_style = style_attrs(border_top_color=color)
        cards = col.get("cards", [])

        cards_html = ""
        for card in cards:
            if not isinstance(card, dict):
                continue
            card_id = attr_text(card.get("id", ""))  # only in dj-key= / data-* (#3904)
            card_title = conditional_escape(str(card.get("title", "")))
            card_href = card.get("href")
            if card_href:
                # draggable="false": a drag that starts on the link drags the
                # card, not the URL.
                card_title = (
                    f'<a class="kanban-card-link" href="{safe_url(card_href)}" '
                    f'draggable="false">{card_title}</a>'
                )
            card_label = card.get("label", "")
            card_sub = card.get("sub", "")
            label_html = (
                f'<span class="kanban-card-label kanban-label-{attr_text(card_label)}">'
                f"{conditional_escape(card_label)}</span>"
                if card_label
                else ""
            )
            sub_html = (
                f'<div class="kanban-card-sub">{conditional_escape(card_sub)}</div>'
                if card_sub
                else ""
            )
            # The columns this card may move to (#4120): the client offers a
            # drop, and a keyboard move, only on those. Guidance, not
            # authorization: the server still checks the move.
            targets = _kanban_targets(card.get("targets"))
            targets_attr = (
                ' data-targets="%s"' % attr_text(" ".join(targets)) if targets is not None else ""
            )
            cards_html += (
                # dj-key anchors each card by its stable id so the VDOM differ
                # reconciles cards by IDENTITY (keyed) across a move, instead of
                # by position. Without it, moving a card shifts per-column child
                # counts and the differ patches against stale positional paths →
                # a storm of failed patches + full html_recovery on every drag
                # (#1678). `data-card-id` is for the drag JS, not the differ.
                # tabindex: a card takes focus for the keyboard move (#4120).
                # role="group" names it (aria-roledescription needs a role),
                # and the board's hidden hint says how to move it.
                f'<div class="kanban-card" dj-key="{card_id}" draggable="true" '
                f'data-card-id="{card_id}" data-col-id="{col_id}"{targets_attr} '
                f'tabindex="0" role="group" aria-roledescription="movable card" '
                f'aria-describedby="{hint_id}">'
                f'<div class="kanban-card-title">{card_title}</div>'
                f"{sub_html}"
                f"{label_html}"
                f"</div>"
            )

        add_btn = (
            f'<button class="kanban-add-card" dj-click="{e_add_card}" '
            f'dj-value-value="{col_id}">+ Add card</button>'
            if e_add_card
            else ""
        )

        cols_html += (
            # dj-key anchors each column by its stable id (keyed reconciliation),
            # so when a card moves the differ matches the same column across
            # renders and resolves its header/count/cards-container children by
            # their stable positions rather than mis-patching positionally
            # (#1678).
            f'<div class="kanban-col" dj-key="{col_id}" '
            f'data-col-id="{col_id}">'
            f'<div class="{header_class}"{header_style}>'
            f'<span class="kanban-col-title">{col_title}</span>'
            f'<span class="kanban-col-count">{len(cards)}</span>'
            f"</div>"
            f'<div class="kanban-cards">{cards_html}</div>'
            f"{add_btn}"
            f"</div>"
        )

    hint = (
        f'<span class="sr-only kanban-hint" id="{hint_id}">Press Space to pick up the card, '
        "the arrow keys to choose a column, Enter to drop it, Escape to cancel.</span>"
    )
    return mark_safe(f'<div class="kanban" data-move-event="{e_move}">{hint}{cols_html}</div>')


# ---------------------------------------------------------------------------
# 53. Rich Text Editor
# ---------------------------------------------------------------------------


@register.simple_tag
def rich_text_editor(
    name: Any = "content",
    value: Any = "",
    event: Any = "update_content",
    placeholder: Any = "Start typing…",
    height: Any = "200px",
    label: Any = "",
    required: Any = False,
) -> SafeString:
    """Render a basic rich text editor (contenteditable + toolbar).

    Toolbar: Bold, Italic, Underline, Strikethrough, | H2, H3, | UL, OL, | Link, Quote, Code
    The content is synced to the server via dj-input on blur.
    """
    if isinstance(required, str):
        required = required.lower() not in ("false", "0", "")

    e_name = attr_text(name)
    # Editor HTML keeps its formatting: values marked safe pass through, and
    # anything else is cleaned to the Markdown allowlist (utils.rich_html).
    e_value = rich_html(value)
    e_event = attr_text(event)
    e_placeholder = attr_text(placeholder)
    e_label = conditional_escape(label)

    e_uid = attr_text(f"rte-{name}")

    label_html = f'<label class="form-label">{e_label}</label>' if label else ""
    req_html = ' <span class="form-required">*</span>' if required else ""

    buttons = [
        ("bold", "B", "bold"),
        ("italic", "I", "italic"),
        ("underline", "U", "underline"),
        ("strikeThrough", "S̶", "strikeThrough"),
        ("|", "", ""),
        ("formatBlock", "H2", "h2"),
        ("formatBlock", "H3", "h3"),
        ("|", "", ""),
        ("insertUnorderedList", "•", "insertUnorderedList"),
        ("insertOrderedList", "1.", "insertOrderedList"),
        ("|", "", ""),
        ("formatBlock", "❝", "blockquote"),
        ("formatBlock", "</>", "pre"),
    ]

    toolbar_html = ""
    for cmd, lbl, arg in buttons:
        if cmd == "|":
            toolbar_html += '<div class="rte-sep"></div>'
        else:
            e_cmd = attr_text(cmd)
            e_lbl = conditional_escape(lbl)
            # The client bundle runs the command on mousedown (keeping the
            # editor's selection); no inline handler.
            toolbar_html += (
                f'<button class="rte-btn" type="button" title="{e_cmd}" '
                f'aria-label="{e_cmd}" data-command="{e_cmd}" '
                f'data-command-arg="{attr_text(arg)}">'
                f"{e_lbl}</button>"
            )

    return mark_safe(
        f'<div class="form-group">'
        f"{label_html}{req_html}"
        f'<div class="rte" id="{e_uid}">'
        f'<div class="rte-toolbar">{toolbar_html}</div>'
        f'<div class="rte-editor" id="{e_uid}-editor" '
        f'contenteditable="true"'
        f"{style_attrs(min_height=style_value('min-height', height) or '200px')} "
        f'data-placeholder="{e_placeholder}" '
        f'role="textbox" aria-multiline="true" '
        f'dj-input="{e_event}">'
        f"{e_value}"
        f"</div>"
        f'<input type="hidden" id="{e_uid}-hidden" name="{e_name}" value="">'
        f"</div>"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Multi-select (#53)
# ---------------------------------------------------------------------------


@register.simple_tag
def multi_select(
    name: Any = "",
    label: Any = "",
    options: Any = None,
    selected: Any = None,
    event: Any = "",
    placeholder: Any = "Search...",
    disabled: Any = False,
) -> SafeString:
    """Render a multi-select checkbox list with search filtering and tag output.

    Args:
        name: form field name
        label: label text above the control
        options: list of dicts {"value":..., "label":...} or list of 2-tuples
        selected: list of currently selected values
        event: dj-change event name
        placeholder: search input placeholder
        disabled: disables the control
    """
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    if options is None:
        options = []
    if selected is None:
        selected = []
    # Normalise selected to list of strings
    selected = [str(s) for s in selected]

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_placeholder = attr_text(placeholder)
    dj_event = attr_text(event or name)
    disabled_attr = " disabled" if disabled else ""

    uid = attr_text(f"ms-{name}")

    def _opt_pair(opt: Any) -> Any:
        if isinstance(opt, dict):
            return str(opt.get("value", "")), str(opt.get("label", ""))
        if isinstance(opt, (list, tuple)) and len(opt) >= 2:
            return str(opt[0]), str(opt[1])
        return str(opt), str(opt)

    # Build tag chips for selected values
    tag_parts = []
    for opt in options:
        ov, ol = _opt_pair(opt)
        if ov in selected:
            tag_parts.append(
                f'<span class="multi-select-tag">'
                f"{conditional_escape(ol)}"
                f'<button type="button" class="multi-select-tag-remove" '
                f'dj-click="{dj_event}" '
                f'dj-value-option="{attr_text(ov)}" dj-value-value:bool="false"'
                f"{disabled_attr}>&times;</button>"
                f"</span>"
            )

    tags_html = f'<div class="multi-select-tags">{"".join(tag_parts)}</div>' if tag_parts else ""

    # Build checkbox list
    cb_parts = []
    for opt in options:
        ov, ol = _opt_pair(opt)
        checked_attr = " checked" if ov in selected else ""
        cb_parts.append(
            f'<label class="multi-select-option">'
            f'<input type="checkbox" name="{e_name}" value="{attr_text(ov)}"'
            f'{checked_attr}{disabled_attr} dj-change="{dj_event}" '
            # A checkbox's change sends only `value` (checked or not); without
            # the option the handler could not tell WHICH box changed.
            f'dj-value-option="{attr_text(ov)}">'
            f" {conditional_escape(ol)}"
            f"</label>"
        )

    label_html = f'<label class="form-label">{e_label}</label>' if label else ""

    return mark_safe(
        f'<div class="multi-select" id="{uid}">'
        f"{label_html}"
        f"{tags_html}"
        f'<input type="text" class="multi-select-search" '
        # Filtering the options is the client bundle's delegated behaviour.
        f'placeholder="{e_placeholder}" aria-label="{e_placeholder}"{disabled_attr}>'
        f'<div class="multi-select-options">{"".join(cb_parts)}</div>'
        f"</div>"
    )


# ---------------------------------------------------------------------------
# OTP Input (#58)
# ---------------------------------------------------------------------------


def otp_input(
    name: Any = "", digits: Any = 6, event: Any = "", label: Any = "", disabled: Any = False
) -> SafeString:
    """Render a one-time-code input with individual digit boxes.

    Args:
        name: form field name (hidden input holds the full code)
        digits: number of digit boxes (4 or 6 typical)
        event: dj-change event name
        label: optional label above the input
        disabled: disables all boxes
    """
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    try:
        digits = int(digits)
    except (ValueError, TypeError):
        digits = 6
    digits = max(1, min(12, digits))

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    dj_event = attr_text(event or name)
    disabled_attr = " disabled" if disabled else ""

    uid = _render_id("otp", name, digits, event, label, disabled)

    box_parts = []
    for i in range(digits):
        box_parts.append(
            f'<input type="text" class="otp-digit" maxlength="1" inputmode="numeric" '
            f'pattern="[0-9]" data-index="{i}" autocomplete="one-time-code"'
            f"{disabled_attr}>"
        )

    label_html = f'<label class="form-label">{e_label}</label>' if label else ""

    return mark_safe(
        f'<div class="otp-input" id="{uid}" data-digits="{digits}">'
        f"{label_html}"
        f'<div class="otp-boxes">{"".join(box_parts)}</div>'
        f'<input type="hidden" name="{e_name}" class="otp-hidden" '
        f'dj-change="{dj_event}">'
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Number Stepper (#59)
# ---------------------------------------------------------------------------


@register.simple_tag
def number_stepper(
    name: Any = "",
    value: Any = 0,
    min_val: Any = None,
    max_val: Any = None,
    step: Any = 1,
    event: Any = "",
    label: Any = "",
    disabled: Any = False,
) -> SafeString:
    """Render a +/- numeric stepper input.

    Args:
        name: form field name
        value: current value
        min_val: minimum allowed value (None = no minimum)
        max_val: maximum allowed value (None = no maximum)
        step: increment/decrement amount
        event: dj-click event name for +/- buttons
        label: optional label
        disabled: disables the control
    """
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    try:
        value = int(value)
    except (ValueError, TypeError):
        value = 0
    try:
        step = int(step)
    except (ValueError, TypeError):
        step = 1

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    dj_event = attr_text(event or name)
    disabled_attr = " disabled" if disabled else ""

    min_attr = f' min="{int(min_val)}"' if min_val is not None else ""
    max_attr = f' max="{int(max_val)}"' if max_val is not None else ""

    label_html = f'<label class="form-label" for="{e_name}">{e_label}</label>' if label else ""

    return mark_safe(
        f'<div class="number-stepper">'
        f"{label_html}"
        f'<div class="number-stepper-controls">'
        f'<button type="button" class="number-stepper-btn number-stepper-dec" '
        f'dj-click="{dj_event}" dj-value-value="dec"{disabled_attr}>&minus;</button>'
        f'<input type="number" class="number-stepper-input" name="{e_name}" '
        f'id="{e_name}" value="{value}" step="{step}"'
        f'{min_attr}{max_attr}{disabled_attr} dj-change="{dj_event}">'
        f'<button type="button" class="number-stepper-btn number-stepper-inc" '
        f'dj-click="{dj_event}" dj-value-value="inc"{disabled_attr}>&plus;</button>'
        f"</div>"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Tag Input (#63)
# ---------------------------------------------------------------------------


def tag_input(
    name: Any = "",
    tags: Any = None,
    suggestions: Any = None,
    event: Any = "",
    placeholder: Any = "Add tag...",
    disabled: Any = False,
    label: Any = "",
) -> SafeString:
    """Render an input that creates dismissible tags.

    Args:
        name: form field name
        tags: list of current tag strings
        suggestions: list of suggestion strings
        event: dj-click event name for add/remove
        placeholder: input placeholder text
        disabled: disables the control
        label: optional label
    """
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    if tags is None:
        tags = []
    if suggestions is None:
        suggestions = []

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_placeholder = attr_text(placeholder)
    dj_event = attr_text(event or name)
    disabled_attr = " disabled" if disabled else ""

    uid = _render_id("ti", name, event, placeholder, label, disabled)

    # Build existing tag chips
    tag_parts = []
    for tag in tags:
        e_tag = conditional_escape(str(tag))
        a_tag = attr_text(tag)  # dj-value-value= / value=; e_tag stays the text (#3904)
        tag_parts.append(
            f'<span class="tag-input-tag">'
            f"{e_tag}"
            f'<button type="button" class="tag-input-remove" '
            f'dj-click="{dj_event}" dj-value-value="remove:{a_tag}"'
            f"{disabled_attr}>&times;</button>"
            f'<input type="hidden" name="{e_name}" value="{a_tag}">'
            f"</span>"
        )

    # Build suggestion datalist
    suggestion_parts = []
    for s in suggestions:
        suggestion_parts.append(f'<option value="{attr_text(s)}">')

    label_html = f'<label class="form-label">{e_label}</label>' if label else ""

    return mark_safe(
        f'<div class="tag-input" id="{uid}">'
        f"{label_html}"
        f'<div class="tag-input-tags">{"".join(tag_parts)}</div>'
        f'<input type="text" class="tag-input-field" '
        f'placeholder="{e_placeholder}" list="{uid}-suggestions"'
        f"{disabled_attr} "
        f'dj-keydown.enter="{dj_event}">'
        f'<datalist id="{uid}-suggestions">{"".join(suggestion_parts)}</datalist>'
        f"</div>"
    )


@contextlib.contextmanager
def _id_scope(context: Any) -> Iterator[None]:
    token = _ID_SCOPE.set(getattr(context, "render_context", None))
    try:
        yield
    finally:
        _ID_SCOPE.reset(token)


# The template tags: the functions above with the render's context, so a default id is unique
# within the render (``_render_id``). Same parameters, so the tags accept what they accepted.
@register.simple_tag(takes_context=True, name="otp_input")
def _otp_input_tag(
    context: Any,
    name: Any = "",
    digits: Any = 6,
    event: Any = "",
    label: Any = "",
    disabled: Any = False,
) -> SafeString:
    with _id_scope(context):
        return otp_input(name, digits, event, label, disabled)


@register.simple_tag(takes_context=True, name="tag_input")
def _tag_input_tag(
    context: Any,
    name: Any = "",
    tags: Any = None,
    suggestions: Any = None,
    event: Any = "",
    placeholder: Any = "Add tag...",
    disabled: Any = False,
    label: Any = "",
) -> SafeString:
    with _id_scope(context):
        return tag_input(name, tags, suggestions, event, placeholder, disabled, label)


# ---------------------------------------------------------------------------
# Input Group (#64)
# ---------------------------------------------------------------------------


class InputGroupNode(template.Node):
    """Wraps child content (addons + input) in an input-group container."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        size = kw.get("size", "md")
        error = kw.get("error", "")
        content = self.nodelist.render(context)
        size_cls = f" input-group-{attr_text(size)}" if size != "md" else ""
        error_cls = " input-group-error" if error else ""
        error_html = (
            f'<span class="form-error-message">{conditional_escape(error)}</span>' if error else ""
        )
        return mark_safe(
            f'<div class="input-group{size_cls}{error_cls}">{content}</div>{error_html}'
        )


class InputAddonNode(template.Node):
    """Renders a prefix/suffix addon inside an input group."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        position = kw.get("position", "prefix")
        content = self.nodelist.render(context)
        return mark_safe(
            f'<span class="input-addon input-addon-{attr_text(position)}">{content}</span>'
        )


@register.tag("input_group")
def do_input_group(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endinput_group",))
    parser.delete_first_token()
    return InputGroupNode(nodelist, kwargs)


@register.tag("input_addon")
def do_input_addon(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endinput_addon",))
    parser.delete_first_token()
    return InputAddonNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Label (#66)
# ---------------------------------------------------------------------------


class DjLabelNode(template.Node):
    """Renders an accessible form label element."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        for_input = kw.get("for", "")
        required = kw.get("required", False)
        if isinstance(required, str):
            required = required.lower() not in ("false", "0", "")
        extra_class = kw.get("class", "")

        content = self.nodelist.render(context)
        for_attr = f' for="{attr_text(for_input)}"' if for_input else ""
        required_span = ' <span class="form-required">*</span>' if required else ""
        cls = f"form-label {attr_text(extra_class)}".strip()

        return mark_safe(f'<label class="{cls}"{for_attr}>{content}{required_span}</label>')


@register.tag("dj_label")
def do_dj_label(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("enddj_label",))
    parser.delete_first_token()
    return DjLabelNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Fieldset (#147)
# ---------------------------------------------------------------------------


class FieldsetNode(template.Node):
    """Renders a styled fieldset with legend."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        legend = kw.get("legend", "")
        disabled = kw.get("disabled", False)
        if isinstance(disabled, str):
            disabled = disabled.lower() not in ("false", "0", "")
        extra_class = kw.get("class", "")

        content = self.nodelist.render(context)
        disabled_attr = " disabled" if disabled else ""
        legend_html = (
            f'<legend class="fieldset-legend">{conditional_escape(legend)}</legend>'
            if legend
            else ""
        )
        cls = f"fieldset {attr_text(extra_class)}".strip()

        return mark_safe(
            f'<fieldset class="{cls}"{disabled_attr}>'
            f"{legend_html}"
            f'<div class="fieldset-content">{content}</div>'
            f"</fieldset>"
        )


@register.tag("fieldset")
def do_fieldset(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endfieldset",))
    parser.delete_first_token()
    return FieldsetNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Toggle Group (#61)
# ---------------------------------------------------------------------------


@register.simple_tag
def toggle_group(
    name: Any = "",
    options: Any = None,
    value: Any = "",
    event: Any = "toggle_select",
    mode: Any = "single",
    disabled: Any = False,
    size: Any = "md",
    form_field: Any = False,
) -> SafeString:
    """Render a segmented toggle button group (radio-style or multi-select).

    The buttons are ``<button type="button">``, so a group inside a form does
    not submit it.

    Args:
        name: group name for identification (and the form field name with
            ``form_field``)
        options: list of dicts with keys: value, label, icon (optional)
        value: currently selected value (or list of values in multi mode)
        event: dj-click event name
        mode: "single" (radio) or "multi" (checkbox-style)
        disabled: disables all buttons
        size: sm, md, lg
        form_field: post the selected value(s) with the form under ``name``,
            from hidden inputs (one per value in multi mode)
    """
    if options is None:
        options = []
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")

    # Every one of these lands in an attribute: ``attr_text`` escapes it whatever it is marked as (#3898)
    e_name = attr_text(name)
    e_event = attr_text(event)
    e_mode = attr_text(mode)
    hidden = _toggle_group_hidden(name, value, mode) if _truthy_flag(form_field) else ""

    size_cls = ""
    if size and size != "md":
        size_cls = f" toggle-group-{attr_text(size)}"
    disabled_cls = " toggle-group-disabled" if disabled else ""

    buttons = []
    for opt in options:
        if not isinstance(opt, dict):
            continue
        opt_value = attr_text(opt.get("value", ""))  # only in dj-value-value= (#3904)
        opt_label = conditional_escape(str(opt.get("label", "")))
        opt_icon = opt.get("icon", "")

        if mode == "multi" and isinstance(value, (list, tuple)):
            is_active = opt.get("value", "") in value
        else:
            is_active = str(opt.get("value", "")) == str(value)

        active_cls = " toggle-group-btn--active" if is_active else ""
        aria_pressed = "true" if is_active else "false"
        disabled_attr = " disabled" if disabled else ""
        click_attr = "" if disabled else f' dj-click="{e_event}" dj-value-value="{opt_value}"'

        icon_html = ""
        if opt_icon:
            icon_html = (
                f'<span class="toggle-group-icon">{conditional_escape(str(opt_icon))}</span>'
            )

        buttons.append(
            f'<button type="button" class="toggle-group-btn{active_cls}" '
            f'aria-pressed="{aria_pressed}" '
            f'dj-value-name="{e_name}" data-djust-optional="name"{click_attr}{disabled_attr}>'
            f"{icon_html}"
            f'<span class="toggle-group-label">{opt_label}</span>'
            f"</button>"
        )

    return mark_safe(
        f'<div class="toggle-group{size_cls}{disabled_cls}" '
        f'role="group" data-mode="{e_mode}">'
        f"{hidden}{''.join(buttons)}"
        f"</div>"
    )


def _toggle_group_hidden(name: Any, value: Any, mode: Any) -> str:
    """The hidden input(s) that post a toggle group's value with its form."""
    if not name:
        return ""
    if mode == "multi" and isinstance(value, (list, tuple)):
        values = list(value)
    else:
        values = [value]
    e_name = attr_text(name)
    return "".join(f'<input type="hidden" name="{e_name}" value="{attr_text(v)}">' for v in values)
