"""Part of ``djust.components.templatetags.djust_components``."""

from __future__ import annotations

from typing import Any
from django.utils.safestring import SafeString
from djust.components.components.rich_select import _VARIANT_NAME_RE as _RICH_SELECT_VARIANT_NAME_RE
from djust.components.utils import component_id_attr as _cid
from djust.components.utils import event_is_off as _off
from djust.components.templatetags._registry import _parse_kv_args
from djust.components.templatetags._registry import _resolve
from djust.components.utils import attr_text
from djust._internal.render.dj_model_bindings import commit_bindings
from django.utils.html import conditional_escape
from djust.components.utils import data_url_attr
from django.utils.html import escape
from djust._internal.render.dj_model_bindings import held_bindings
from django.utils.safestring import mark_safe
from djust.components.templatetags._registry import register
from djust.components.utils import srcset_attr
from djust.components.utils import style_attrs
from djust.components.utils import style_value
from django import template
from djust.components._alias_deprecation import warn_alias
from djust.components.templatetags._core_helpers import (
    _from_bound_field,
    _handler_operands,
    _plain_kwargs,
    _truthy_flag,
    field_aria_attrs,
)


# ---------------------------------------------------------------------------
# Floating Action Button (#65)
# ---------------------------------------------------------------------------


@register.simple_tag
def fab(
    icon: Any = "+",
    event: Any = "",
    position: Any = "bottom-right",
    label: Any = "",
    size: Any = "md",
    variant: Any = "primary",
    disabled: Any = False,
    actions: Any = None,
) -> SafeString:
    """Render a floating action button with optional speed-dial actions.

    Args:
        icon: icon text/emoji for the FAB
        event: dj-click event name
        position: bottom-right, bottom-left, top-right, top-left
        label: accessible label / tooltip text
        size: sm, md, lg
        variant: primary, secondary, danger, success
        disabled: disables the FAB
        actions: list of dicts with keys: icon, event, label (speed-dial)
    """
    if actions is None:
        actions = []
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")

    e_icon = conditional_escape(icon)
    e_event = attr_text(event)
    e_label = attr_text(label)

    valid_positions = ("bottom-right", "bottom-left", "top-right", "top-left")
    pos_cls = position if position in valid_positions else "bottom-right"
    pos_cls = attr_text(pos_cls)

    size_cls = ""
    if size and size != "md":
        size_cls = f" fab-{attr_text(size)}"
    variant_cls = f" fab-{attr_text(variant)}"
    disabled_attr = " disabled" if disabled else ""
    click_attr = "" if disabled or not event else f' dj-click="{e_event}"'
    aria_label = f' aria-label="{e_label}"' if label else ""

    actions_html = ""
    if actions:
        action_items = []
        for act in actions:
            if not isinstance(act, dict):
                continue
            act_icon = conditional_escape(str(act.get("icon", "")))
            act_event = attr_text(act.get("event", ""))  # only in dj-click= (#3904)
            act_label = attr_text(act.get("label", ""))  # only in aria-label= (#3904)
            act_click = f' dj-click="{act_event}"' if act_event and not disabled else ""
            act_aria = f' aria-label="{act_label}"' if act_label else ""
            action_items.append(
                f'<button class="fab-action"{act_click}{act_aria}{disabled_attr}>'
                f'<span class="fab-action-icon">{act_icon}</span>'
                f"</button>"
            )
        if action_items:
            actions_html = f'<div class="fab-actions">{"".join(action_items)}</div>'

    return mark_safe(
        f'<div class="fab-container fab-{pos_cls}">'
        f"{actions_html}"
        f'<button class="fab{size_cls}{variant_cls}"{click_attr}{aria_label}{disabled_attr}>'
        f'<span class="fab-icon">{e_icon}</span>'
        f"</button>"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Split Button (#133)
# ---------------------------------------------------------------------------


@register.simple_tag
def split_button(
    label: Any = "",
    event: Any = "",
    options: Any = None,
    variant: Any = "primary",
    size: Any = "md",
    disabled: Any = False,
    loading: Any = False,
    is_open: Any = False,
    toggle_event: Any = "toggle_split_menu",
    component_id: Any = "",
    **kwargs: Any,
) -> SafeString:
    """Render a split button with primary action and dropdown secondary actions.

    Args:
        label: primary button text
        event: dj-click event for primary action
        options: list of dicts with keys: label, event
        variant: primary, secondary, danger, success
        size: sm, md, lg
        disabled: disables all buttons
        loading: shows spinner on primary, disables all
        is_open: whether the dropdown menu is open
        toggle_event: dj-click event for toggle button; a declared ``Dropdown`` answers
            the default (#4134)
        component_id: the ``Dropdown`` the toggle drives, when a view declares two

    Deprecated aliases (still accepted, removed no earlier than 3.0.0):
        open → is_open
    """
    # Deprecated to 3.0 (#4207): accept 'open' kwarg
    if "open" in kwargs:
        warn_alias("{% split_button %}", "open", "is_open")
        is_open = kwargs.pop("open")

    if options is None:
        options = []
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    if isinstance(loading, str):
        loading = loading.lower() not in ("false", "0", "")
    if isinstance(is_open, str):
        is_open = is_open.lower() not in ("false", "0", "")

    e_label = conditional_escape(label)
    e_event = escape(event)
    e_toggle = escape(toggle_event)

    variant_cls = f" split-btn-{escape(variant)}"
    size_cls = ""
    if size and size != "md":
        size_cls = f" split-btn-{escape(size)}"
    loading_cls = " split-btn-loading" if loading else ""
    disabled_attr = " disabled" if disabled or loading else ""
    click_attr = "" if disabled or loading or not event else f' dj-click="{e_event}"'

    spinner_html = '<span class="split-btn-spinner"></span>' if loading else ""

    option_items = []
    for opt in options:
        if not isinstance(opt, dict):
            continue
        opt_label = conditional_escape(str(opt.get("label", "")))
        opt_event = attr_text(opt.get("event", ""))  # only in dj-click= (#3904)
        opt_click = f' dj-click="{opt_event}"' if opt_event and not disabled else ""
        opt_disabled = " disabled" if disabled else ""
        option_items.append(
            f'<button class="split-btn-option" role="menuitem"{opt_click}{opt_disabled}>'
            f"{opt_label}</button>"
        )

    open_data = "true" if is_open else "false"
    toggle_disabled = " disabled" if disabled or loading else ""
    toggle_click = "" if disabled or loading else f' dj-click="{e_toggle}"{_cid(component_id)}'

    menu_html = ""
    if option_items:
        menu_html = (
            f'<div class="split-btn-menu" role="menu" data-open="{open_data}">'
            f"{''.join(option_items)}"
            f"</div>"
        )

    return mark_safe(
        f'<div class="split-btn{variant_cls}{size_cls}{loading_cls}">'
        f'<button class="split-btn-primary"{click_attr}{disabled_attr}>'
        f"{spinner_html}"
        f'<span class="split-btn-label">{e_label}</span>'
        f"</button>"
        f'<button class="split-btn-toggle"{toggle_click}{toggle_disabled} '
        f'aria-expanded="{open_data}" aria-haspopup="true">'
        f'<span class="split-btn-caret">&#9662;</span>'
        f"</button>"
        f"{menu_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Scroll Area
# ---------------------------------------------------------------------------


class ScrollAreaNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        max_height = kw.get("max_height", "400px")
        custom_class = kw.get("custom_class", "")
        label = kw.get("label", "Scrollable content")

        e_custom_class = attr_text(str(custom_class))
        e_label = attr_text(str(label))

        content = self.nodelist.render(context)

        cls = "dj-scroll-area"
        if e_custom_class:
            cls += f" {e_custom_class}"

        return mark_safe(
            f'<div class="{cls}" role="region" aria-label="{e_label}" tabindex="0"'
            f"{style_attrs(max_height=style_value('max-height', max_height) or '400px', overflow_y='auto', css=_SCROLL_AREA_CSS)}>"
            f"{content}</div>"
        )


#: ``{% scroll_area %}``'s inline style, as it has always been written (#3979: default mode).
_SCROLL_AREA_CSS = (
    "--dj-scroll-area-max-height: {}; max-height: var(--dj-scroll-area-max-height); overflow-y: {};"
)


@register.tag("scroll_area")
def do_scroll_area(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endscroll_area",))
    parser.delete_first_token()
    return ScrollAreaNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Callout / Blockquote
# ---------------------------------------------------------------------------


class CalloutNode(template.Node):
    ICONS = {
        "info": "&#9432;",  # circled i
        "warning": "&#9888;",  # warning sign
        "danger": "&#9888;",  # warning sign
        "success": "&#10004;",  # check mark
    }

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        callout_type = kw.get("variant", kw.get("type", "default"))
        title = kw.get("title", "")
        icon = kw.get("icon", "")
        custom_class = kw.get("custom_class", "")

        e_type = attr_text(str(callout_type))
        e_title = conditional_escape(str(title))
        e_icon = conditional_escape(str(icon))
        e_custom_class = attr_text(str(custom_class))

        content = self.nodelist.render(context)

        cls = "dj-callout"
        if callout_type != "default":
            cls += f" dj-callout--{e_type}"
        if e_custom_class:
            cls += f" {e_custom_class}"

        icon_html = ""
        if e_icon:
            icon_html = f'<span class="dj-callout__icon">{e_icon}</span>'
        elif callout_type in self.ICONS:
            icon_html = f'<span class="dj-callout__icon">{self.ICONS[callout_type]}</span>'

        title_html = ""
        if e_title:
            title_html = f'<div class="dj-callout__title">{e_title}</div>'

        return mark_safe(
            f'<div class="{cls}">'
            f"{icon_html}"
            f'<div class="dj-callout__body">'
            f"{title_html}"
            f'<div class="dj-callout__content">{content}</div>'
            f"</div>"
            f"</div>"
        )


@register.tag("callout")
def do_callout(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endcallout",))
    parser.delete_first_token()
    return CalloutNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Aspect Ratio
# ---------------------------------------------------------------------------


class AspectRatioNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        ratio = kw.get("ratio", "16/9")
        custom_class = kw.get("custom_class", "")

        e_custom_class = attr_text(str(custom_class))

        content = self.nodelist.render(context)

        cls = "dj-aspect-ratio"
        if e_custom_class:
            cls += f" {e_custom_class}"

        return mark_safe(
            f'<div class="{cls}"{style_attrs(aspect_ratio=style_value("aspect-ratio", ratio) or "16/9", css="aspect-ratio: {};")}>{content}</div>'
        )


@register.tag("aspect_ratio")
def do_aspect_ratio(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endaspect_ratio",))
    parser.delete_first_token()
    return AspectRatioNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Description List
# ---------------------------------------------------------------------------


class DescriptionListNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        items = kw.get("items", [])
        layout = kw.get("layout", "vertical")
        custom_class = kw.get("custom_class", "")

        e_custom_class = attr_text(str(custom_class))

        cls = "dj-dl"
        if layout == "horizontal":
            cls += " dj-dl--horizontal"
        if e_custom_class:
            cls += f" {e_custom_class}"

        dl_items = []
        if isinstance(items, (list, tuple)):
            for item in items:
                if isinstance(item, dict):
                    term = conditional_escape(str(item.get("term", "")))
                    detail = conditional_escape(str(item.get("detail", "")))
                    dl_items.append(
                        f'<div class="dj-dl__pair">'
                        f'<dt class="dj-dl__term">{term}</dt>'
                        f'<dd class="dj-dl__detail">{detail}</dd>'
                        f"</div>"
                    )

        return mark_safe(f'<dl class="{cls}">{"".join(dl_items)}</dl>')


@register.tag("description_list")
def do_description_list(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return DescriptionListNode(kwargs)


# ---------------------------------------------------------------------------
# Sticky Header
# ---------------------------------------------------------------------------


class StickyHeaderNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        offset = kw.get("offset", "0")
        z_index = kw.get("z_index", "10")
        custom_class = kw.get("custom_class", "")

        e_custom_class = attr_text(str(custom_class))

        content = self.nodelist.render(context)

        cls = "dj-sticky-header"
        if e_custom_class:
            cls += f" {e_custom_class}"

        sticky = style_attrs(
            position="sticky",
            top=style_value("top", offset) or "0",
            z_index=style_value("z-index", z_index) or "10",
            css="position: {}; top: {}; z-index: {};",
        )
        return mark_safe(f'<div class="{cls}"{sticky}>{content}</div>')


@register.tag("sticky_header")
def do_sticky_header(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endsticky_header",))
    parser.delete_first_token()
    return StickyHeaderNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Notification Badge
# ---------------------------------------------------------------------------


class NotificationBadgeNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        try:
            count = int(kw.get("count", 0))
        except (ValueError, TypeError):
            count = 0
        try:
            max_count = int(kw.get("max", 99))
        except (ValueError, TypeError):
            max_count = 99
        dot = kw.get("dot", False)
        pulse = kw.get("pulse", False)
        size = kw.get("size", "md")
        custom_class = kw.get("custom_class", "")

        e_size = attr_text(str(size))
        e_custom_class = attr_text(str(custom_class))

        cls = f"dj-notification-badge dj-notification-badge--{e_size}"
        if pulse:
            cls += " dj-notification-badge--pulse"
        if e_custom_class:
            cls += f" {e_custom_class}"

        if dot:
            return mark_safe(f'<span class="{cls} dj-notification-badge--dot"></span>')

        display = f"{max_count}+" if count > max_count else str(count)
        if count <= 0:
            return ""

        return mark_safe(f'<span class="{cls}">{display}</span>')


@register.tag("notification_badge")
def do_notification_badge(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return NotificationBadgeNode(kwargs)


# ---------------------------------------------------------------------------
# Segmented Progress
# ---------------------------------------------------------------------------


class SegmentedProgressNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        steps = kw.get("steps", [])
        if not isinstance(steps, (list, tuple)):
            steps = []
        try:
            current = int(kw.get("current", 0))
        except (ValueError, TypeError):
            current = 0
        size = kw.get("size", "md")
        custom_class = kw.get("custom_class", "")

        e_size = attr_text(str(size))
        e_custom_class = attr_text(str(custom_class))

        cls = f"dj-segmented-progress dj-segmented-progress--{e_size}"
        if e_custom_class:
            cls += f" {e_custom_class}"

        segments = []
        for i, step in enumerate(steps):
            label = (
                conditional_escape(str(step))
                if isinstance(step, str)
                else conditional_escape(str(step.get("label", "")))
                if isinstance(step, dict)
                else conditional_escape(str(step))
            )
            step_num = i + 1
            if step_num < current:
                state = "completed"
            elif step_num == current:
                state = "active"
            else:
                state = "pending"
            segments.append(
                f'<div class="dj-segmented-progress__step dj-segmented-progress__step--{state}">'
                f'<div class="dj-segmented-progress__indicator">{step_num}</div>'
                f'<div class="dj-segmented-progress__label">{label}</div>'
                f"</div>"
            )

        # Connector lines between steps
        parts = []
        for i, seg in enumerate(segments):
            parts.append(seg)
            if i < len(segments) - 1:
                step_num = i + 1
                line_state = "completed" if step_num < current else "pending"
                parts.append(
                    f'<div class="dj-segmented-progress__connector dj-segmented-progress__connector--{line_state}"></div>'
                )

        return mark_safe(f'<div class="{cls}">{"".join(parts)}</div>')


@register.tag("segmented_progress")
def do_segmented_progress(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return SegmentedProgressNode(kwargs)


# ---------------------------------------------------------------------------
# Progress Circle
# ---------------------------------------------------------------------------


class ProgressCircleNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        try:
            value = max(0, min(100, int(kw.get("value", 0))))
        except (ValueError, TypeError):
            value = 0
        size = kw.get("size", "md")
        color = kw.get("color", "primary")
        show_value = kw.get("show_value", True)
        custom_class = kw.get("custom_class", "")

        e_size = attr_text(str(size))
        e_color = attr_text(str(color))
        e_custom_class = attr_text(str(custom_class))

        sizes = {"sm": 48, "md": 80, "lg": 120}
        dim = sizes.get(str(size), 80)
        stroke_widths = {"sm": 4, "md": 6, "lg": 8}
        stroke_w = stroke_widths.get(str(size), 6)

        radius = (dim - stroke_w) / 2
        circumference = 2 * 3.14159265 * radius
        dash_offset = circumference * (1 - value / 100)

        cls = f"dj-progress-circle dj-progress-circle--{e_size} dj-progress-circle--{e_color}"
        if e_custom_class:
            cls += f" {e_custom_class}"

        value_html = ""
        if show_value:
            font_sizes = {"sm": "0.625rem", "md": "1rem", "lg": "1.5rem"}
            fs = font_sizes.get(str(size), "1rem")
            value_html = (
                f'<text x="{dim / 2}" y="{dim / 2}" '
                f'class="dj-progress-circle__value" '
                f'text-anchor="middle" dominant-baseline="central"'
                f"{style_attrs(font_size=fs)}>"
                f"{value}%</text>"
            )

        return mark_safe(
            f'<div class="{cls}" role="progressbar" '
            f'aria-valuenow="{value}" aria-valuemin="0" aria-valuemax="100">'
            f'<svg width="{dim}" height="{dim}" viewBox="0 0 {dim} {dim}">'
            f'<circle class="dj-progress-circle__track" '
            f'cx="{dim / 2}" cy="{dim / 2}" r="{radius}" '
            f'fill="none" stroke-width="{stroke_w}"/>'
            f'<circle class="dj-progress-circle__fill" '
            f'cx="{dim / 2}" cy="{dim / 2}" r="{radius}" '
            f'fill="none" stroke-width="{stroke_w}" '
            f'stroke-dasharray="{circumference:.2f}" '
            f'stroke-dashoffset="{dash_offset:.2f}" '
            f'stroke-linecap="round" '
            f'transform="rotate(-90 {dim / 2} {dim / 2})"/>'
            f"{value_html}"
            f"</svg></div>"
        )


@register.tag("progress_circle")
def do_progress_circle(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ProgressCircleNode(kwargs)


# ---------------------------------------------------------------------------
# Status Indicator
# ---------------------------------------------------------------------------


class StatusIndicatorNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        status = kw.get("status", "offline")
        label = kw.get("label", "")
        pulse = kw.get("pulse", False)
        size = kw.get("size", "md")
        custom_class = kw.get("custom_class", "")
        live = _truthy_flag(kw.get("live", False))

        e_label = conditional_escape(str(label))
        e_size = attr_text(str(size))
        e_custom_class = attr_text(str(custom_class))

        # Map statuses to colors
        status_colors = {
            "online": "green",
            "degraded": "yellow",
            "offline": "red",
            "maintenance": "blue",
        }
        color = status_colors.get(str(status), "gray")

        cls = f"dj-status-indicator dj-status-indicator--{e_size} dj-status-indicator--{color}"
        if pulse:
            cls += " dj-status-indicator--pulse"
        if e_custom_class:
            cls += f" {e_custom_class}"

        dot_html = '<span class="dj-status-indicator__dot"></span>'
        label_html = f'<span class="dj-status-indicator__label">{e_label}</span>' if label else ""

        # A label that is part of the page is not a status message (WCAG 4.1.3): a live role on
        # every instance announces each one when its text changes, and a table with one per row
        # has dozens. ``live=True`` is for the one indicator that updates in place.
        role = ' role="status"' if live else ""
        return mark_safe(f'<span class="{cls}"{role}>{dot_html}{label_html}</span>')


@register.tag("status_indicator")
def do_status_indicator(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return StatusIndicatorNode(kwargs)


# ---------------------------------------------------------------------------
# Loading Overlay
# ---------------------------------------------------------------------------


class LoadingOverlayNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        active = kw.get("active", False)
        text = kw.get("text", "")
        spinner_size = kw.get("spinner_size", "md")
        custom_class = kw.get("custom_class", "")

        content = self.nodelist.render(context)

        e_spinner_size = attr_text(str(spinner_size))
        e_custom_class = attr_text(str(custom_class))
        e_text = conditional_escape(str(text))

        cls = "dj-loading-overlay-wrap"
        if e_custom_class:
            cls += f" {e_custom_class}"

        overlay_html = ""
        if active:
            text_html = f'<span class="dj-loading-overlay__text">{e_text}</span>' if text else ""
            overlay_html = (
                f'<div class="dj-loading-overlay">'
                f'<div class="dj-loading-overlay__spinner dj-loading-overlay__spinner--{e_spinner_size}"></div>'
                f"{text_html}"
                f"</div>"
            )

        return mark_safe(f'<div class="{cls}">{content}{overlay_html}</div>')


@register.tag("loading_overlay")
def do_loading_overlay(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endloading_overlay",))
    parser.delete_first_token()
    return LoadingOverlayNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Announcement Bar
# ---------------------------------------------------------------------------


class AnnouncementBarNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        bar_type = kw.get("variant", kw.get("type", "info"))
        dismissible = kw.get("dismissible", False)
        dismiss_event = kw.get("dismiss_event", "dismiss_announcement")
        custom_class = kw.get("custom_class", "")

        content = self.nodelist.render(context)

        e_bar_type = attr_text(str(bar_type))
        e_dismiss_event = attr_text(str(dismiss_event))
        e_custom_class = attr_text(str(custom_class))

        cls = f"dj-announcement-bar dj-announcement-bar--{e_bar_type}"
        if e_custom_class:
            cls += f" {e_custom_class}"

        close_html = ""
        # ``dismiss_event=None`` (or ``False``, ``""``) is the off state (#4134);
        # ``component_id=`` names which ``AnnouncementBar`` it drives.
        if dismissible and not _off(dismiss_event):
            close_html = (
                f'<button class="dj-announcement-bar__close" '
                f'dj-click="{e_dismiss_event}"{_cid(kw.get("component_id"))}>&times;</button>'
            )

        return mark_safe(
            f'<div class="{cls}" role="banner" aria-live="polite">'
            f'<div class="dj-announcement-bar__content">{content}</div>'
            f"{close_html}"
            f"</div>"
        )


@register.tag("announcement_bar")
def do_announcement_bar(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endannouncement_bar",))
    parser.delete_first_token()
    return AnnouncementBarNode(nodelist, kwargs)


def _rich_select_resolve_variant(opt: Any, variant_map: Any) -> Any:
    """Mirror of RichSelect._resolve_variant for the template-tag entry point."""
    explicit = opt.get("variant", "")
    if explicit:
        return explicit if _RICH_SELECT_VARIANT_NAME_RE.match(str(explicit)) else "default"
    if variant_map:
        mapped = variant_map.get(str(opt.get("value", "")), "")
        if mapped:
            return mapped if _RICH_SELECT_VARIANT_NAME_RE.match(str(mapped)) else "default"
    return "default"


@register.simple_tag
def rich_select(
    name: Any = "",
    options: Any = None,
    value: Any = "",
    event: Any = "",
    placeholder: Any = "Select...",
    disabled: Any = False,
    searchable: Any = False,
    label: Any = "",
    variant_map: Any = None,
    id: Any = "",
    error: Any = "",
    helper: Any = "",
    describedby: Any = "",
    invalid: Any = False,
    field: Any = None,
) -> SafeString:
    """Render a rich select dropdown where each option can include icons, images,
    descriptions, badges, or variant coloring alongside the label.

    Args:
        name: form field name
        options: list of dicts with keys: value, label, and optional icon, image,
                 description, badge, variant
        value: currently selected value
        event: dj-click event name for selection
        placeholder: text shown when nothing is selected
        disabled: disables the control; suppresses trigger variant tint
        searchable: adds a search input to filter options
        label: optional label above the control
        variant_map: optional dict mapping option value → variant name;
                     applied to any option that doesn't already declare its
                     own ``variant`` key. Variants: info, success, warning,
                     danger, muted (plus implicit default).
        id: element id; defaults to ``rs-<name>`` so renders are stable.
        error / helper: an error message / help text under the control, both
            described by the trigger (``<id>-error`` / ``<id>-helper``)
        describedby: extra element ids for the trigger's ``aria-describedby``
        invalid: marks the trigger ``aria-invalid`` (an ``error`` does too)
        field: a Django BoundField; fills name, label, value, error and help
            text from it

    Opening, closing, keyboard toggling and search filtering are the client
    bundle's delegated ``.rich-select`` behaviour: the markup carries no inline
    handler, so it works under a strict CSP.
    """
    if field is not None:
        filled = _from_bound_field(
            field,
            {"name": name, "label": label, "value": value, "error": error, "helper": helper},
        )
        name, label, value = filled["name"], filled["label"], filled["value"]
        error, helper = filled["error"], filled["helper"]
        auto_id = getattr(field, "auto_id", None)
        if not id and auto_id:
            id = auto_id
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    if isinstance(searchable, str):
        searchable = searchable.lower() not in ("false", "0", "")
    if options is None:
        options = []
    if variant_map is None:
        variant_map = {}

    value = str(value) if value else ""

    e_name = attr_text(name)
    e_placeholder = conditional_escape(placeholder)
    e_label = conditional_escape(label)
    dj_event = attr_text(event or name)
    disabled_attr = " disabled" if disabled else ""
    disabled_cls = " rich-select--disabled" if disabled else ""

    uid = attr_text(id or f"rs-{name}")
    field_attr = (
        f' dj-value-field="{e_name}"' if field is not None or str(event) == "validate_field" else ""
    )
    listbox_id = f"{uid}-listbox"

    # Build selected display
    selected_opt = None
    for opt in options:
        if isinstance(opt, dict) and str(opt.get("value", "")) == value:
            selected_opt = opt
            break

    # Trigger mirrors the selected option's variant when enabled. See
    # the programmatic RichSelect class for rationale.
    trigger_variant_cls = ""
    if selected_opt and not disabled:
        v = _rich_select_resolve_variant(selected_opt, variant_map)
        if v != "default":
            trigger_variant_cls = f" rich-select-trigger--variant-{v}"

    if selected_opt:
        selected_html = _rich_select_option_html(selected_opt, is_display=True)
    else:
        selected_html = f'<span class="rich-select-placeholder">{e_placeholder}</span>'

    # Build option list. Each option closes the dropdown on click; the
    # subsequent dj-click round-trip re-renders with the new value.
    opt_parts = []
    for opt in options:
        if not isinstance(opt, dict):
            continue
        ov = str(opt.get("value", ""))
        active_cls = " rich-select-option--active" if ov == value else ""
        v = _rich_select_resolve_variant(opt, variant_map)
        variant_cls = f" rich-select-option--variant-{v}" if v != "default" else ""
        opt_html = _rich_select_option_html(opt, is_display=False)
        opt_parts.append(
            f'<div class="rich-select-option{active_cls}{variant_cls}" '
            f'dj-value-value="{attr_text(ov)}" '
            f'dj-click="{dj_event}"{field_attr} '
            f'role="option" aria-selected="{"true" if ov == value else "false"}">'
            f"{opt_html}"
            f"</div>"
        )

    search_html = ""
    if searchable:
        search_html = (
            '<div class="rich-select-search">'
            '<input type="text" class="rich-select-search-input" '
            'placeholder="Search..." aria-label="Search options">'
            "</div>"
        )

    label_html = f'<label class="form-label">{e_label}</label>' if label else ""

    # Disabled pickers are not focusable; the client behaviour ignores
    # triggers inside ``.rich-select--disabled``.
    tabindex = "-1" if disabled else "0"
    aria_disabled = ' aria-disabled="true"' if disabled else ""
    # the text of the prefix: field_aria_attrs escapes the ids it joins, once (#4009)
    aria_field = field_aria_attrs(str(id or f"rs-{name}"), error, helper, describedby, invalid)
    helper_html = (
        f'<span class="form-helper" id="{uid}-helper">{conditional_escape(helper)}</span>'
        if helper
        else ""
    )
    error_html = (
        f'<span class="form-error-message" id="{uid}-error">{conditional_escape(error)}</span>'
        if error
        else ""
    )

    return mark_safe(
        f'<div class="rich-select{disabled_cls}" id="{uid}">'
        f"{label_html}"
        f'<input type="hidden" name="{e_name}" value="{attr_text(value)}">'
        f'<div class="rich-select-trigger{trigger_variant_cls}" '
        f'tabindex="{tabindex}" role="combobox" aria-controls="{listbox_id}" '
        f'aria-expanded="false" aria-haspopup="listbox"{aria_field}{aria_disabled}{disabled_attr}>'
        f"{selected_html}"
        f'<span class="rich-select-chevron" aria-hidden="true">&#9662;</span>'
        f"</div>"
        f'<div class="rich-select-dropdown" role="listbox" id="{listbox_id}">'
        f"{search_html}"
        f"{''.join(opt_parts)}"
        f"</div>"
        f"{error_html}{helper_html}"
        f"</div>"
    )


def _rich_select_option_html(opt: Any, is_display: Any = False) -> Any:
    """Render the inner HTML for a rich select option."""
    parts = []
    icon = opt.get("icon", "")
    image = opt.get("image", "")
    label = conditional_escape(str(opt.get("label", "")))
    description = opt.get("description", "")
    badge_text = opt.get("badge", "")

    if image:
        parts.append(
            f'<img class="rich-select-option-image" src="{data_url_attr(image, image=True)}" alt="">'
        )
    elif icon:
        parts.append(
            f'<span class="rich-select-option-icon">{conditional_escape(str(icon))}</span>'
        )

    text_parts = [f'<span class="rich-select-option-label">{label}</span>']
    if description:
        text_parts.append(
            f'<span class="rich-select-option-desc">{conditional_escape(str(description))}</span>'
        )

    parts.append(f'<span class="rich-select-option-text">{"".join(text_parts)}</span>')

    if badge_text:
        parts.append(
            f'<span class="rich-select-option-badge">{conditional_escape(str(badge_text))}</span>'
        )

    return "".join(parts)


# ---------------------------------------------------------------------------
# Data Grid (#54)
# ---------------------------------------------------------------------------


@register.simple_tag
def data_grid(
    columns: Any = None,
    rows: Any = None,
    row_key: Any = "id",
    edit_event: Any = "grid_cell_edit",
    resizable: Any = True,
    frozen_left: Any = 0,
    frozen_right: Any = 0,
    striped: Any = False,
    compact: Any = False,
    keyboard_nav: Any = True,
    new_row_event: Any = "",
    delete_row_event: Any = "",
    custom_class: Any = "",
) -> SafeString:
    """Render an editable data grid — spreadsheet-like component.

    Distinct from data_table: the grid is optimised for cell-level editing with
    keyboard navigation, column resize, and frozen columns.

    Args:
        columns: list of dicts with keys: key, label, width (optional),
                 editable (bool, default True), type (text|number|select),
                 options (for select type), frozen (left|right|None)
        rows: list of dicts keyed by column keys
        row_key: key field for row identity (default "id")
        edit_event: dj-click event fired on cell edit commit
        resizable: enable column resize handles
        frozen_left: number of columns frozen on the left
        frozen_right: number of columns frozen on the right
        striped: alternating row backgrounds
        compact: reduced cell padding
        keyboard_nav: enable arrow-key cell navigation
        new_row_event: event name for Add Row button (hidden if empty)
        delete_row_event: event name for row deletion
        custom_class: additional CSS classes
    """
    if columns is None:
        columns = []
    if rows is None:
        rows = []
    if isinstance(resizable, str):
        resizable = resizable.lower() not in ("false", "0", "")
    if isinstance(striped, str):
        striped = striped.lower() not in ("false", "0", "")
    if isinstance(compact, str):
        compact = compact.lower() not in ("false", "0", "")
    if isinstance(keyboard_nav, str):
        keyboard_nav = keyboard_nav.lower() not in ("false", "0", "")

    e_edit_event = escape(edit_event)
    e_custom_class = escape(custom_class)
    e_new_row_event = escape(new_row_event)
    e_delete_row_event = escape(delete_row_event)

    wrapper_cls = "data-grid-wrapper"
    if striped:
        wrapper_cls += " data-grid-striped"
    if compact:
        wrapper_cls += " data-grid-compact"
    if e_custom_class:
        wrapper_cls += f" {e_custom_class}"

    wrapper_attrs = f'class="{wrapper_cls}"'
    if resizable:
        wrapper_attrs += ' data-resizable="true"'
    if keyboard_nav:
        wrapper_attrs += ' data-keyboard-nav="true"'
    wrapper_attrs += f' data-edit-event="{e_edit_event}"'

    # --- Header ---
    header_cells = []
    for idx, col in enumerate(columns):
        if not isinstance(col, dict):
            continue
        col_key = attr_text(col.get("key", ""))  # only in data-col-key= (#3904)
        col_label = conditional_escape(str(col.get("label", col.get("key", ""))))
        width = col.get("width", "")
        style = style_attrs(width=width, min_width=width)
        frozen_cls = ""
        if idx < frozen_left:
            frozen_cls = " data-grid-frozen-left"
        elif frozen_right and idx >= len(columns) - frozen_right:
            frozen_cls = " data-grid-frozen-right"
        resize_attr = ' data-resizable="true"' if resizable else ""
        header_cells.append(
            f'<th class="data-grid-header-cell{frozen_cls}" '
            f'data-col-key="{col_key}"{style}{resize_attr}>'
            f"{col_label}</th>"
        )

    # Add delete column header if delete_row_event is set
    if delete_row_event:
        header_cells.append('<th class="data-grid-header-cell data-grid-actions-col"></th>')

    # --- Body rows ---
    body_rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rk = attr_text(row.get(row_key, ""))  # only in dj-value-value= / data-row-key= (#3904)
        cells = []
        for idx, col in enumerate(columns):
            if not isinstance(col, dict):
                continue
            col_key_raw = str(col.get("key", ""))
            col_key = attr_text(col_key_raw)  # only in data-col-key= (#3904)
            cell_val = conditional_escape(str(row.get(col_key_raw, "")))
            editable = col.get("editable", True)
            if isinstance(editable, str):
                editable = editable.lower() not in ("false", "0", "")
            col_type = col.get("type", "text")

            frozen_cls = ""
            if idx < frozen_left:
                frozen_cls = " data-grid-frozen-left"
            elif frozen_right and idx >= len(columns) - frozen_right:
                frozen_cls = " data-grid-frozen-right"

            edit_attr = ' data-editable="true"' if editable else ""
            type_attr = f' data-type="{attr_text(col_type)}"'

            cells.append(
                f'<td class="data-grid-cell{frozen_cls}" '
                f'data-col-key="{col_key}" tabindex="-1"'
                f"{edit_attr}{type_attr}>"
                f"{cell_val}</td>"
            )

        # Delete button cell
        if delete_row_event:
            cells.append(
                f'<td class="data-grid-cell data-grid-actions-col">'
                f'<button class="data-grid-delete-btn" '
                f'dj-click="{e_delete_row_event}" dj-value-value="{rk}" '
                f'title="Delete row">&times;</button>'
                f"</td>"
            )

        body_rows.append(f'<tr class="data-grid-row" data-row-key="{rk}">{"".join(cells)}</tr>')

    # --- Add Row button ---
    add_row_html = ""
    if new_row_event:
        add_row_html = (
            f'<div class="data-grid-toolbar">'
            f'<button class="data-grid-add-btn" dj-click="{e_new_row_event}">+ Add Row</button>'
            f"</div>"
        )

    # Hidden triggers for edit events
    trigger_html = (
        f'<button class="data-grid-edit-trigger" hidden dj-click="{e_edit_event}"></button>'
    )

    return mark_safe(
        f"<div {wrapper_attrs}>"
        f'<div class="data-grid-scroll">'
        f'<table class="data-grid" role="grid">'
        f"<thead><tr>{''.join(header_cells)}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        f"</table>"
        f"</div>"
        f"{trigger_html}"
        f"{add_row_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Streaming Text
# ---------------------------------------------------------------------------


class StreamingTextNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        stream_event = kw.get("stream_event", "stream_chunk")
        text = kw.get("text", "")
        markdown = kw.get("markdown", False)
        auto_scroll = kw.get("auto_scroll", True)
        cursor = kw.get("cursor", True)
        custom_class = kw.get("custom_class", "")

        e_stream_event = escape(str(stream_event))
        e_custom_class = escape(str(custom_class))

        cls = "dj-streaming-text"
        if cursor:
            cls += " dj-streaming-text--cursor"
        if e_custom_class:
            cls += f" {e_custom_class}"

        attrs = [
            f'class="{cls}"',
            f'data-stream-event="{e_stream_event}"',
        ]
        if auto_scroll:
            attrs.append('data-auto-scroll="true"')
        if markdown:
            attrs.append('data-markdown="true"')

        attrs_str = " ".join(attrs)
        e_text = conditional_escape(str(text))
        return mark_safe(
            f'<div {attrs_str}><div class="dj-streaming-text__content">{e_text}</div></div>'
        )


@register.tag("streaming_text")
def do_streaming_text(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return StreamingTextNode(kwargs)


# ---------------------------------------------------------------------------
# Connection Status Bar
# ---------------------------------------------------------------------------


class ConnectionStatusNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        custom_class = kw.get("custom_class", "")
        reconnecting_text = kw.get("reconnecting_text", "Reconnecting...")
        connected_text = kw.get("connected_text", "Reconnected")

        e_custom_class = attr_text(str(custom_class))
        e_reconnecting_text = conditional_escape(str(reconnecting_text))
        a_reconnecting_text = attr_text(str(reconnecting_text))
        e_connected_text = attr_text(str(connected_text))

        cls = "dj-connection-status"
        if e_custom_class:
            cls += f" {e_custom_class}"

        return mark_safe(
            f'<div class="{cls}" '
            f'data-reconnecting-text="{a_reconnecting_text}" '
            f'data-connected-text="{e_connected_text}" '
            f'role="status" aria-live="polite" hidden>'
            f'<span class="dj-connection-status__text">{e_reconnecting_text}</span>'
            f"</div>"
        )


@register.tag("connection_status")
def do_connection_status(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ConnectionStatusNode(kwargs)


# ---------------------------------------------------------------------------
# Live Counter
# ---------------------------------------------------------------------------


class LiveCounterNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        try:
            value = int(kw.get("value", 0))
        except (ValueError, TypeError):
            value = 0
        label = kw.get("label", "")
        stream_event = kw.get("stream_event", "counter_update")
        custom_class = kw.get("custom_class", "")
        size = kw.get("size", "md")

        e_stream_event = attr_text(str(stream_event))
        e_label = conditional_escape(str(label))
        e_custom_class = attr_text(str(custom_class))
        e_size = attr_text(str(size))

        cls = f"dj-live-counter dj-live-counter--{e_size}"
        if e_custom_class:
            cls += f" {e_custom_class}"

        label_html = ""
        if e_label:
            label_html = f'<span class="dj-live-counter__label">{e_label}</span>'

        return mark_safe(
            f'<div class="{cls}" data-stream-event="{e_stream_event}">'
            f'<span class="dj-live-counter__value" data-value="{value}">{value}</span>'
            f"{label_html}"
            f"</div>"
        )


@register.tag("live_counter")
def do_live_counter(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return LiveCounterNode(kwargs)


# ---------------------------------------------------------------------------
# Toast Container (Server Event Toast)
# ---------------------------------------------------------------------------


class ToastContainerNode(template.Node):
    ALLOWED_POSITIONS = {
        "top-left",
        "top-right",
        "top-center",
        "bottom-left",
        "bottom-right",
        "bottom-center",
    }

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        position = str(kw.get("position", "top-right"))
        if position not in self.ALLOWED_POSITIONS:
            position = "top-right"
        custom_class = kw.get("custom_class", "")
        max_toasts = kw.get("max_toasts", 5)

        e_custom_class = attr_text(str(custom_class))

        try:
            max_toasts = int(max_toasts)
        except (ValueError, TypeError):
            max_toasts = 5

        cls = f"dj-toast-container dj-toast-container--{position}"
        if e_custom_class:
            cls += f" {e_custom_class}"

        return mark_safe(
            f'<div class="{cls}" '
            f'data-max-toasts="{max_toasts}" '
            f'role="region" aria-live="polite" aria-label="Notifications">'
            f"</div>"
        )


@register.tag("server_toast_container")
def do_server_toast_container(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ToastContainerNode(kwargs)


# ---------------------------------------------------------------------------
# Scroll to Top (#125)
# ---------------------------------------------------------------------------


@register.simple_tag
def scroll_to_top(
    threshold: Any = "300px", label: Any = "Back to top", custom_class: Any = ""
) -> SafeString:
    """Floating button that appears after scrolling past a threshold.

    Args:
        threshold: scroll distance before button appears (default "300px")
        label: accessible button label
        custom_class: additional CSS classes
    """
    e_threshold = attr_text(threshold)
    e_label = attr_text(label)
    e_cls = attr_text(custom_class)

    cls = "dj-scroll-to-top"
    if e_cls:
        cls += f" {e_cls}"

    return mark_safe(
        f'<button class="{cls}" '
        f'data-threshold="{e_threshold}" '
        f'aria-label="{e_label}" '
        f'title="{e_label}" '
        f"hidden>"
        f'<svg width="20" height="20" viewBox="0 0 20 20" fill="none" '
        f'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
        f'stroke-linejoin="round">'
        f'<path d="M10 16V4M10 4l-6 6M10 4l6 6"/>'
        f"</svg>"
        f"</button>"
    )


# ---------------------------------------------------------------------------
# Code Snippet (#139)
# ---------------------------------------------------------------------------


@register.simple_tag
def code_snippet(code: Any = "", language: Any = "", custom_class: Any = "") -> SafeString:
    """Code block with copy button and language badge.

    Args:
        code: source code text
        language: programming language label
        custom_class: additional CSS classes
    """
    e_code = conditional_escape(code)
    e_lang = conditional_escape(language)
    e_cls = attr_text(custom_class)

    cls = "dj-code-snippet"
    if e_cls:
        cls += f" {e_cls}"

    lang_badge = ""
    if language:
        lang_badge = f'<span class="dj-code-snippet__lang">{e_lang}</span>'

    return mark_safe(
        f'<div class="{cls}">'
        f'<div class="dj-code-snippet__header">'
        f"{lang_badge}"
        f'<button class="dj-code-snippet__copy" aria-label="Copy code" '
        f'type="button">Copy</button>'
        f"</div>"
        f'<pre class="dj-code-snippet__pre">'
        f'<code class="dj-code-snippet__code">{e_code}</code>'
        f"</pre>"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Responsive Image (#140)
# ---------------------------------------------------------------------------


@register.simple_tag
def responsive_image(
    src: Any = "",
    alt: Any = "",
    aspect_ratio: Any = "",
    lazy: Any = True,
    srcset: Any = "",
    sizes: Any = "",
    placeholder: Any = "",
    custom_class: Any = "",
) -> SafeString:
    """Picture element with srcset, lazy loading, and blur-up placeholder.

    Args:
        src: image URL
        alt: alt text
        aspect_ratio: CSS aspect-ratio (e.g. "16/9")
        lazy: enable native lazy loading (default True)
        srcset: srcset attribute value
        sizes: sizes attribute value
        placeholder: blur-up placeholder image URL
        custom_class: additional CSS classes
    """
    if isinstance(lazy, str):
        lazy = lazy.lower() not in ("false", "0", "")

    e_src = data_url_attr(src, image=True)
    e_alt = attr_text(alt)
    e_cls = attr_text(custom_class)

    cls = "dj-responsive-image"
    if placeholder:
        cls += " dj-responsive-image--blur-up"
    if e_cls:
        cls += f" {e_cls}"

    style = ""
    if aspect_ratio:
        style = style_attrs(aspect_ratio=aspect_ratio)

    img_attrs = [f'src="{e_src}"', f'alt="{e_alt}"']
    if lazy:
        img_attrs.append('loading="lazy"')
    e_srcset = srcset_attr(srcset, honor_safe=False)
    if e_srcset:
        img_attrs.append(f'srcset="{e_srcset}"')
    if sizes:
        img_attrs.append(f'sizes="{attr_text(sizes)}"')

    img_tag = f'<img {" ".join(img_attrs)} class="dj-responsive-image__img">'

    placeholder_html = ""
    if placeholder:
        e_ph = data_url_attr(placeholder, image=True)
        placeholder_html = (
            f'<img src="{e_ph}" alt="" class="dj-responsive-image__placeholder" aria-hidden="true">'
        )

    return mark_safe(f'<div class="{cls}"{style}>{placeholder_html}{img_tag}</div>')


# ---------------------------------------------------------------------------
# Relative Time (#146)
# ---------------------------------------------------------------------------


@register.simple_tag
def relative_time(
    datetime: Any = "", auto_update: Any = True, interval: Any = 60, custom_class: Any = ""
) -> SafeString:
    """Display a datetime as relative text ("3 hours ago") with auto-update.

    Args:
        datetime: ISO datetime string or datetime object
        auto_update: enable client-side interval updates (default True)
        interval: update interval in seconds (default 60)
        custom_class: additional CSS classes
    """
    if isinstance(auto_update, str):
        auto_update = auto_update.lower() not in ("false", "0", "")

    e_cls = attr_text(custom_class)
    cls = "dj-relative-time"
    if e_cls:
        cls += f" {e_cls}"

    iso_val = ""
    if datetime:
        if hasattr(datetime, "isoformat"):
            iso_val = datetime.isoformat()
        else:
            iso_val = str(datetime)

    e_iso = conditional_escape(iso_val)
    a_iso = attr_text(iso_val)
    auto_str = "true" if auto_update else "false"

    try:
        interval_val = int(interval)
    except (ValueError, TypeError):
        interval_val = 60

    return mark_safe(
        f'<time class="{cls}" '
        f'datetime="{a_iso}" '
        f'data-auto-update="{auto_str}" '
        f'data-interval="{interval_val}">'
        f"{e_iso}"
        f"</time>"
    )


# ---------------------------------------------------------------------------
# Copyable Text (#153)
# ---------------------------------------------------------------------------


class CopyableTextNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        copied_label = kw.get("copied_label", "Copied!")
        custom_class = kw.get("custom_class", "")

        content = self.nodelist.render(context).strip()

        e_content = conditional_escape(content)
        a_content = attr_text(content)
        e_label = conditional_escape(copied_label)
        a_label = attr_text(copied_label)
        e_cls = attr_text(custom_class)

        cls = "dj-copyable-text"
        if e_cls:
            cls += f" {e_cls}"

        return mark_safe(
            f'<span class="{cls}" '
            f'data-copy-text="{a_content}" '
            f'data-copied-label="{a_label}" '
            f'role="button" tabindex="0" '
            f'aria-label="Click to copy">'
            f'<span class="dj-copyable-text__value">{e_content}</span>'
            f'<span class="dj-copyable-text__tooltip" aria-hidden="true">{e_label}</span>'
            f"</span>"
        )


@register.tag("copyable_text")
def do_copyable_text(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endcopyable_text",))
    parser.delete_first_token()
    return CopyableTextNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Theme Toggle (#138)
# ---------------------------------------------------------------------------


_THEME_TOGGLE_MODES = (
    ("light", "sun", "Light"),
    ("dark", "moon", "Dark"),
    ("system", "computer-desktop", "System"),
)


def render_theme_toggle(
    current: Any = "system",
    event: Any = "",
    custom_class: Any = "",
    toggle_id: Any = "",
) -> SafeString:
    """Markup for ``{% theme_toggle %}``, shared by the Django tag and the Rust handler.

    Each button is a ``role="radio"`` carrying ``data-theme-mode``: djust.theming's
    ``theme.js`` (loaded by ``{% theme_head %}``) switches the mode on a click of
    any ``[data-theme-mode]`` element, and the client bundle does the same when
    ``theme.js`` is absent, so the toggle needs no extra script and no inline
    handler. No id is generated, so two renders produce the same markup.
    """
    from djust.components.icons import render_icon

    current = str(current or "system")
    e_current = attr_text(current)
    e_event = attr_text(event) if event else ""
    cls = "dj-theme-toggle"
    if custom_class:
        cls += f" {attr_text(custom_class)}"
    id_attr = f' id="{attr_text(toggle_id)}"' if toggle_id else ""

    buttons = []
    for mode, icon, label in _THEME_TOGGLE_MODES:
        checked = mode == current
        active = " dj-theme-toggle__btn--active" if checked else ""
        click = f' dj-click="{e_event}" dj-value-value="{mode}"' if e_event else ""
        buttons.append(
            f'<button type="button" class="dj-theme-toggle__btn{active}" role="radio" '
            f'data-theme-mode="{mode}" aria-checked="{"true" if checked else "false"}"{click} '
            f'aria-label="{label} theme" title="{label}">{render_icon(icon, size="sm")}</button>'
        )
    return mark_safe(
        f'<div class="{cls}"{id_attr} data-current="{e_current}" '
        f'role="radiogroup" aria-label="Color theme">{"".join(buttons)}</div>'
    )


class ThemeToggleNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        return render_theme_toggle(
            current=kw.get("current", "system"),
            event=kw.get("event", ""),
            custom_class=kw.get("custom_class", ""),
            toggle_id=kw.get("id", ""),
        )


@register.tag("theme_toggle")
def do_theme_toggle(parser: Any, token: Any) -> template.Node:
    """{% theme_toggle current="system" event="set_theme" %}"""
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ThemeToggleNode(kwargs)


# ---------------------------------------------------------------------------
# Page Header (#179)
# ---------------------------------------------------------------------------

_page_header_actions_key = "__page_header_actions__"
_page_header_actions_bindings_key = "__page_header_actions_bindings__"


class PageHeaderActionsNode(template.Node):
    """``{% page_header_actions %}``: drawn by ``PageHeaderActionsHandler`` (#4331), the one
    implementation. Inside a ``{% page_header %}`` the parent reads the content from the context
    and draws the slot itself, so the node stashes it there and draws nothing."""

    def __init__(self, nodelist: Any) -> None:
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import PageHeaderActionsHandler

        with held_bindings() as body_bindings:
            content = self.nodelist.render(context)
        if context.get(_page_header_actions_key) is None:
            commit_bindings(body_bindings)
            return mark_safe(PageHeaderActionsHandler().render([], content, {}))
        # Stash the rendered actions content on the context for the parent, with its dj-model
        # bindings: they count only for the content the parent draws.
        context[_page_header_actions_key] = content
        context[_page_header_actions_bindings_key] = body_bindings
        return ""


class PageHeaderNode(template.Node):
    """Structured page-level header with title, optional subtitle/description,
    optional breadcrumb slot, and right-aligned action buttons area."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import render_page_header

        kw = _plain_kwargs(self.kwargs, context)
        # Render child nodelist — this may include page_header_actions which
        # stashes its content in the context.
        # The key lives only for this body (a pushed scope): a standalone
        # ``{% page_header_actions %}`` after the header must not see it.
        with context.push(**{_page_header_actions_key: "", _page_header_actions_bindings_key: ()}):
            breadcrumb_content = self.nodelist.render(context)
            actions_html = context.get(_page_header_actions_key, "")
            commit_bindings(context.get(_page_header_actions_bindings_key, ()))
        return mark_safe(render_page_header(kw, breadcrumb_content, actions_html))


@register.tag("page_header")
def do_page_header(parser: Any, token: Any) -> template.Node:
    """{% page_header title="Products" subtitle="Manage inventory" %}...{% endpage_header %}"""
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endpage_header",))
    parser.delete_first_token()
    return PageHeaderNode(nodelist, kwargs)


@register.tag("page_header_actions")
def do_page_header_actions(parser: Any, token: Any) -> template.Node:
    """{% page_header_actions %}...{% endpage_header_actions %}"""
    nodelist = parser.parse(("endpage_header_actions",))
    parser.delete_first_token()
    return PageHeaderActionsNode(nodelist)


# ---------------------------------------------------------------------------
# FORM ESSENTIALS (v1.5)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Sidebar Nav (#86)
# ---------------------------------------------------------------------------


def _native_kwargs(kwargs: Any, context: Any) -> dict[str, Any]:
    """A node's arguments resolved, as the native handler's ``render_kwargs`` reads them
    (``rust_handlers.python_operands``, #4331)."""
    from djust.components.rust_handlers import python_operands

    return python_operands({k: _resolve(v, context) for k, v in kwargs.items()})


class SidebarItemNode(template.Node):
    """``{% sidebar_item %}``: drawn by ``SidebarItemHandler`` (#4331), the one implementation.
    Its rendered body (sub-items at any depth, or any other markup) is the item's submenu."""

    def __init__(self, kwargs: Any, nodelist: Any) -> None:
        self.kwargs = kwargs
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import SidebarItemHandler

        kw = _native_kwargs(self.kwargs, context)
        return mark_safe(SidebarItemHandler().render_kwargs(kw, self.nodelist.render(context)))


class SidebarSectionNode(template.Node):
    """``{% sidebar_section %}``: drawn by ``SidebarSectionHandler`` (#4331)."""

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import SidebarSectionHandler

        return mark_safe(
            SidebarSectionHandler().render_kwargs(_native_kwargs(self.kwargs, context))
        )


class SidebarNode(template.Node):
    """``{% sidebar %}``: drawn by ``SidebarHandler`` (#4331), the one implementation. The body
    is rendered as the native block handler is handed it: every item, section and other markup
    in it is kept, and the sidebar's ``active=`` reaches the items through their markers."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import SidebarHandler

        kw = _native_kwargs(self.kwargs, context)
        return mark_safe(SidebarHandler().render_kwargs(kw, self.nodelist.render(context)))


@register.tag("sidebar")
def do_sidebar(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endsidebar",))
    parser.delete_first_token()
    return SidebarNode(nodelist, kwargs)


@register.tag("sidebar_item")
def do_sidebar_item(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endsidebar_item",))
    parser.delete_first_token()
    return SidebarItemNode(kwargs, nodelist)


@register.tag("sidebar_section")
def do_sidebar_section(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return SidebarSectionNode(kwargs)


# ---------------------------------------------------------------------------
# Navigation Menu (#90)
# ---------------------------------------------------------------------------


class NavItemNode(template.Node):
    """``{% nav_item %}``: drawn by ``NavItemHandler`` (#4331), the one implementation.

    The item renders its own body first, as the native block handler is handed it (#3873,
    #3878): a body holding nav items makes it a dropdown, at any depth and inside ``{% if %}`` /
    ``{% for %}``. Without ``active=`` of its own it leaves a marker the enclosing
    ``{% nav_menu %}`` resolves against the menu's ``active``.
    """

    def __init__(self, kwargs: Any, nodelist: Any) -> None:
        self.kwargs = kwargs
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import NavItemHandler

        kw = _native_kwargs(self.kwargs, context)
        return mark_safe(NavItemHandler().render_kwargs(kw, self.nodelist.render(context)))


class NavMenuNode(template.Node):
    """``{% nav_menu %}``: drawn by ``NavMenuHandler`` (#4331), the one implementation."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import NavMenuHandler

        kw = _native_kwargs(self.kwargs, context)
        return mark_safe(NavMenuHandler().render_kwargs(kw, self.nodelist.render(context)))


@register.tag("nav_menu")
def do_nav_menu(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endnav_menu",))
    parser.delete_first_token()
    return NavMenuNode(nodelist, kwargs)


@register.tag("nav_item")
def do_nav_item(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endnav_item",))
    parser.delete_first_token()
    return NavItemNode(kwargs, nodelist)


# ---------------------------------------------------------------------------
# App Shell (#167)
# ---------------------------------------------------------------------------


class AppSidebarNode(template.Node):
    """``{% app_sidebar %}``: drawn by ``AppSidebarHandler`` (#4331). Inside an
    ``{% app_shell %}`` the shell places what it draws."""

    def __init__(self, nodelist: Any) -> None:
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import AppSidebarHandler

        return mark_safe(AppSidebarHandler().render([], self.nodelist.render(context), {}))


class AppHeaderNode(template.Node):
    """``{% app_header %}``: drawn by ``AppHeaderHandler`` (#4331). Inside an
    ``{% app_shell %}`` the shell places what it draws."""

    def __init__(self, nodelist: Any) -> None:
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import AppHeaderHandler

        return mark_safe(AppHeaderHandler().render([], self.nodelist.render(context), {}))


class AppContentNode(template.Node):
    """``{% app_content %}``: drawn by ``AppContentHandler`` (#4331). Inside an
    ``{% app_shell %}`` the shell places what it draws."""

    def __init__(self, nodelist: Any) -> None:
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import AppContentHandler

        return mark_safe(AppContentHandler().render([], self.nodelist.render(context), {}))


class AppShellNode(template.Node):
    """``{% app_shell %}``: drawn by ``AppShellHandler`` (#4331), the one renderer, from the whole
    rendered body: the slot tags draw their own wrappers, the handler places the sidebar first and
    keeps every other body (content outside the slots used to be dropped here) in template order.
    Django's engine only: the Rust engine draws the tag natively (the root-proof protocol)."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import AppShellHandler

        content = self.nodelist.render(context)
        kw = _handler_operands(self.kwargs, context)
        return mark_safe(AppShellHandler().render_kwargs(kw, content))


@register.tag("app_shell")
def do_app_shell(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endapp_shell",))
    parser.delete_first_token()
    return AppShellNode(nodelist, kwargs)


@register.tag("app_sidebar")
def do_app_sidebar(parser: Any, token: Any) -> template.Node:
    nodelist = parser.parse(("endapp_sidebar",))
    parser.delete_first_token()
    return AppSidebarNode(nodelist)


@register.tag("app_header")
def do_app_header(parser: Any, token: Any) -> template.Node:
    nodelist = parser.parse(("endapp_header",))
    parser.delete_first_token()
    return AppHeaderNode(nodelist)


@register.tag("app_content")
def do_app_content(parser: Any, token: Any) -> template.Node:
    nodelist = parser.parse(("endapp_content",))
    parser.delete_first_token()
    return AppContentNode(nodelist)


# ---------------------------------------------------------------------------
# Toolbar (#87)
# ---------------------------------------------------------------------------


class ToolbarSeparatorNode(template.Node):
    """``{% toolbar_separator %}``: drawn by ``ToolbarSeparatorHandler`` (#4331)."""

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import ToolbarSeparatorHandler

        return mark_safe(ToolbarSeparatorHandler().render([], {}))


class ToolbarOverflowNode(template.Node):
    """``{% toolbar_overflow %}``: drawn by ``ToolbarOverflowHandler`` (#4331)."""

    def __init__(self, nodelist: Any) -> None:
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import ToolbarOverflowHandler

        return mark_safe(ToolbarOverflowHandler().render([], self.nodelist.render(context), {}))


class ToolbarNode(template.Node):
    """``{% toolbar %}``: drawn by ``ToolbarHandler`` (#4331), the one implementation. The
    children between two ``{% toolbar_separator %}`` form one ``dj-toolbar__group`` (they used to
    be wrapped one node at a time, which split ``<button>{{ x }}</button>`` across three groups)."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import ToolbarHandler

        kw = _native_kwargs(self.kwargs, context)
        return mark_safe(ToolbarHandler().render_kwargs(kw, self.nodelist.render(context)))


@register.tag("toolbar")
def do_toolbar(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endtoolbar",))
    parser.delete_first_token()
    return ToolbarNode(nodelist, kwargs)


@register.tag("toolbar_separator")
def do_toolbar_separator(parser: Any, token: Any) -> template.Node:
    return ToolbarSeparatorNode()


@register.tag("toolbar_overflow")
def do_toolbar_overflow(parser: Any, token: Any) -> template.Node:
    nodelist = parser.parse(("endtoolbar_overflow",))
    parser.delete_first_token()
    return ToolbarOverflowNode(nodelist)


# ---------------------------------------------------------------------------
# Inline Edit (#88)
# ---------------------------------------------------------------------------


class InlineEditNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        value = kw.get("value", "")
        event = kw.get("event", "inline_edit")
        field = kw.get("field", "")
        input_type = kw.get("type", "text")
        placeholder = kw.get("placeholder", "")
        custom_class = kw.get("class", "")
        editing = kw.get("editing", False)

        e_value = conditional_escape(str(value))
        a_value = attr_text(str(value))
        e_event = attr_text(event)
        e_field = attr_text(field)
        e_placeholder = attr_text(placeholder)
        e_input_type = attr_text(input_type)

        cls = "dj-inline-edit"
        if editing:
            cls += " dj-inline-edit--editing"
        if custom_class:
            cls += f" {attr_text(custom_class)}"

        if editing:
            return mark_safe(
                f'<span class="{cls}">'
                f'<input class="dj-inline-edit__input" type="{e_input_type}" '
                f'value="{a_value}" placeholder="{e_placeholder}" '
                f'data-field="{e_field}" '
                f'dj-keydown.enter="{e_event}" '
                f'dj-blur="{e_event}" '
                f'dj-keydown.escape="inline_edit_cancel" '
                f"autofocus></span>"
            )
        else:
            return mark_safe(
                f'<span class="{cls}" dj-click="inline_edit_start" '
                f'dj-value-field="{e_field}" title="Click to edit">'
                f'<span class="dj-inline-edit__display">{e_value}</span>'
                f'<span class="dj-inline-edit__icon">&#9998;</span></span>'
            )


@register.tag("inline_edit")
def do_inline_edit(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return InlineEditNode(kwargs)
