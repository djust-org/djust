"""Part of ``djust.components.templatetags.djust_components``."""

from __future__ import annotations

from typing import Any
from django.utils.safestring import SafeString
from djust.components.utils import component_id_attr as _cid
import json as _json
from djust.components.utils import event_is_off as _off
from djust.components.templatetags._registry import _parse_kv_args
from djust.components.templatetags._registry import _resolve
from djust.components.utils import unique_ids as _unique_ids
from djust.components.utils import attr_text
from djust.components.components.dashboard_grid import clamp_cells
from djust.components.components.dashboard_grid import clamp_columns
from django.utils.html import conditional_escape
from djust.components.utils import data_url_attr
from django.utils.html import escape
from django.utils.safestring import mark_safe
from djust.components.templatetags._registry import register
from djust.components.utils import safe_css_length
from djust.components.utils import safe_url
from djust.components.utils import style_attrs
from djust.components.utils import style_value
from django import template
from djust.components.templatetags._core_helpers import _handler_operands


# ---------------------------------------------------------------------------
# Wizard / Multi-step Form
# ---------------------------------------------------------------------------


class WizardNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        steps = kw.get("steps", [])
        active = kw.get("active", "")
        event = kw.get("event", "set_step")
        show_numbers = kw.get("show_numbers", True)
        custom_class = kw.get("class", "")

        e_event = escape(str(event))
        e_class = escape(str(custom_class))
        cid_attr = _cid(kw.get("component_id"))

        classes = ["dj-wizard"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        if not isinstance(steps, list):
            steps = []

        # Find active index
        active_idx = 0
        for i, step in enumerate(steps):
            if isinstance(step, dict) and str(step.get("id")) == str(active):
                active_idx = i
                break

        # Step indicators
        indicators = []
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            step_id = attr_text(step.get("id", ""))  # only in dj-value-value= (#3904)
            step_label = conditional_escape(str(step.get("label", "")))
            step_cls = "dj-wizard__step"
            if i < active_idx:
                step_cls += " dj-wizard__step--completed"
            elif i == active_idx:
                step_cls += " dj-wizard__step--active"

            number_html = ""
            if show_numbers:
                number_html = f'<span class="dj-wizard__number">{i + 1}</span>'

            indicators.append(
                f'<button class="{step_cls}" '
                f'dj-click="{e_event}" dj-value-value="{step_id}"{cid_attr}>'
                f"{number_html}"
                f'<span class="dj-wizard__label">{step_label}</span></button>'
            )

        nav_items = []
        for i, ind in enumerate(indicators):
            nav_items.append(ind)
            if i < len(indicators) - 1:
                conn_cls = "dj-wizard__connector"
                if i < active_idx:
                    conn_cls += " dj-wizard__connector--completed"
                nav_items.append(f'<div class="{conn_cls}"></div>')

        nav = f'<nav class="dj-wizard__nav" role="tablist">{"".join(nav_items)}</nav>'

        content = self.nodelist.render(context)

        return mark_safe(
            f'<div class="{class_str}">{nav}<div class="dj-wizard__body">{content}</div></div>'
        )


@register.tag("wizard")
def do_wizard(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endwizard",))
    parser.delete_first_token()
    return WizardNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Bottom Sheet
# ---------------------------------------------------------------------------


class BottomSheetNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        title = kw.get("title", "")
        is_open = kw.get("open", False)
        close_event = kw.get("close_event", "close_sheet")
        custom_class = kw.get("class", "")

        if not is_open:
            return ""

        e_title = conditional_escape(str(title))
        e_close = escape(str(close_event))
        e_class = escape(str(custom_class))
        # ``component_id=`` names which ``Sheet`` the close controls drive; ``close_event=None``
        # (or ``False``, ``""``) is the off state: no scrim click and no × (#4134).
        cid_attr = _cid(kw.get("component_id"))
        closable = not _off(close_event)
        scrim_click = f' dj-click="{e_close}"{cid_attr}' if closable else ""
        close_btn = (
            f'<button class="dj-bottom-sheet__close" dj-click="{e_close}"{cid_attr}>&times;</button>'
            if closable
            else ""
        )

        classes = ["dj-bottom-sheet"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        content = self.nodelist.render(context)

        title_html = ""
        if title:
            title_html = f'<h3 class="dj-bottom-sheet__title">{e_title}</h3>'

        return mark_safe(
            f'<div class="dj-bottom-sheet__backdrop">'
            f'<div class="dj-scrim"{scrim_click}></div>'
            f'<div class="{class_str}">'
            f'<div class="dj-bottom-sheet__handle"><div class="dj-bottom-sheet__handle-bar"></div></div>'
            f'<div class="dj-bottom-sheet__header">'
            f"{title_html}"
            f"{close_btn}"
            f"</div>"
            f'<div class="dj-bottom-sheet__body">{content}</div>'
            f"</div></div>"
        )


@register.tag("bottom_sheet")
def do_bottom_sheet(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endbottom_sheet",))
    parser.delete_first_token()
    return BottomSheetNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Infinite Scroll
# ---------------------------------------------------------------------------


class InfiniteScrollNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        load_event = kw.get("load_event", "load_more")
        threshold = kw.get("threshold", "200px")
        loading = kw.get("loading", False)
        finished = kw.get("finished", False)
        custom_class = kw.get("class", "")

        e_event = escape(str(load_event))
        e_threshold = escape(str(threshold))
        e_class = escape(str(custom_class))

        classes = ["dj-infinite-scroll"]
        if loading:
            classes.append("dj-infinite-scroll--loading")
        if finished:
            classes.append("dj-infinite-scroll--finished")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        content = self.nodelist.render(context)

        sentinel = ""
        if loading:
            sentinel = (
                '<div class="dj-infinite-scroll__spinner" role="status" aria-label="Loading"></div>'
            )
        elif finished:
            sentinel = '<div class="dj-infinite-scroll__done">No more items</div>'

        return mark_safe(
            f'<div class="{class_str}" dj-hook="InfiniteScroll" '
            f'data-event="{e_event}" data-threshold="{e_threshold}">'
            f'<div class="dj-infinite-scroll__content">{content}</div>'
            f"{sentinel}</div>"
        )


@register.tag("infinite_scroll")
def do_infinite_scroll(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endinfinite_scroll",))
    parser.delete_first_token()
    return InfiniteScrollNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Countdown / Timer
# ---------------------------------------------------------------------------


class CountdownNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        target = kw.get("target", "")
        event = kw.get("event", "")
        show_days = kw.get("show_days", True)
        show_seconds = kw.get("show_seconds", True)
        labels = kw.get("labels", {})
        custom_class = kw.get("class", "")

        e_target = escape(str(target))
        e_event = escape(str(event)) if event else ""
        e_class = escape(str(custom_class))

        classes = ["dj-countdown"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        event_attr = f' data-event="{e_event}"' if e_event else ""

        default_labels = {
            "days": "Days",
            "hours": "Hours",
            "minutes": "Minutes",
            "seconds": "Seconds",
        }
        if isinstance(labels, dict):
            merged = {**default_labels, **labels}
        else:
            merged = default_labels

        segments = []
        if show_days:
            segments.append(
                f'<div class="dj-countdown__segment">'
                f'<span class="dj-countdown__value" data-unit="days">00</span>'
                f'<span class="dj-countdown__label">{conditional_escape(merged["days"])}</span></div>'
            )
        segments.append(
            f'<div class="dj-countdown__segment">'
            f'<span class="dj-countdown__value" data-unit="hours">00</span>'
            f'<span class="dj-countdown__label">{conditional_escape(merged["hours"])}</span></div>'
        )
        segments.append(
            f'<div class="dj-countdown__segment">'
            f'<span class="dj-countdown__value" data-unit="minutes">00</span>'
            f'<span class="dj-countdown__label">{conditional_escape(merged["minutes"])}</span></div>'
        )
        if show_seconds:
            segments.append(
                f'<div class="dj-countdown__segment">'
                f'<span class="dj-countdown__value" data-unit="seconds">00</span>'
                f'<span class="dj-countdown__label">{conditional_escape(merged["seconds"])}</span></div>'
            )

        separators = []
        for i, seg in enumerate(segments):
            separators.append(seg)
            if i < len(segments) - 1:
                separators.append('<span class="dj-countdown__separator">:</span>')

        return mark_safe(
            f'<div class="{class_str}" dj-hook="Countdown" '
            f'data-target="{e_target}"{event_attr} '
            f'role="timer">{"".join(separators)}</div>'
        )


@register.tag("countdown")
def do_countdown(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return CountdownNode(kwargs)


# ---------------------------------------------------------------------------
# Cookie Consent Banner
# ---------------------------------------------------------------------------


class CookieConsentNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        message = kw.get("message", "We use cookies to improve your experience.")
        accept_event = kw.get("accept_event", "accept_cookies")
        reject_event = kw.get("reject_event", "")
        accept_label = kw.get("accept_label", "Accept")
        reject_label = kw.get("reject_label", "Decline")
        privacy_url = kw.get("privacy_url", "")
        show_reject = kw.get("show_reject", True)
        position = kw.get("position", "bottom")
        custom_class = kw.get("class", "")

        e_msg = conditional_escape(str(message))
        e_accept = escape(str(accept_event))
        e_accept_label = conditional_escape(str(accept_label))
        e_class = escape(str(custom_class))

        classes = ["dj-cookie-consent", f"dj-cookie-consent--{escape(str(position))}"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        content = self.nodelist.render(context) if self.nodelist else ""

        msg_text = content.strip() if content.strip() else e_msg

        privacy_html = ""
        if privacy_url:
            e_url = safe_url(str(privacy_url))
            privacy_html = f' <a href="{e_url}" class="dj-cookie-consent__link">Privacy Policy</a>'

        buttons = [
            f'<button class="dj-cookie-consent__accept" '
            f'dj-click="{e_accept}">{e_accept_label}</button>'
        ]

        if show_reject and reject_event:
            e_reject = escape(str(reject_event))
            e_reject_label = conditional_escape(str(reject_label))
            buttons.append(
                f'<button class="dj-cookie-consent__reject" '
                f'dj-click="{e_reject}">{e_reject_label}</button>'
            )

        return mark_safe(
            f'<div class="{class_str}" role="banner" aria-label="Cookie consent">'
            f'<p class="dj-cookie-consent__message">{msg_text}{privacy_html}</p>'
            f'<div class="dj-cookie-consent__actions">{"".join(buttons)}</div>'
            f"</div>"
        )


@register.tag("cookie_consent")
def do_cookie_consent(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endcookie_consent",))
    parser.delete_first_token()
    return CookieConsentNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Form Array
# ---------------------------------------------------------------------------


class FormArrayNode(template.Node):
    """``{% form_array %}``: drawn by ``FormArrayHandler`` (#4331), the one renderer. The node
    renders its body once per row (#930) and hands the rendered rows over; the Rust engine runs
    this node too (``RAW_BODY_TAGS``), so both engines repeat the body the same way."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import FormArrayHandler

        raw_rows = _resolve(self.kwargs["rows"], context) if "rows" in self.kwargs else None
        if "rows" not in self.kwargs:
            rows: list[Any] = [{"value": ""}]
        elif isinstance(raw_rows, (list, tuple)):
            rows = list(raw_rows)
        else:
            rows = [{"value": ""}]
        kw = _handler_operands({k: v for k, v in self.kwargs.items() if k != "rows"}, context)

        # If the block holds markup, it is rendered once per row with ``row``, ``row_index``
        # and ``forloop`` pushed, so a caller lays out each row::
        #
        #     {% form_array name="items" rows=rows %}
        #       <input name="items[{{ row_index }}][label]" value="{{ row.label }}">
        #     {% endform_array %}
        #
        # A blank block keeps the single-input-per-row default.
        has_inner = bool(self.nodelist) and any(
            not (isinstance(n, template.base.TextNode) and not n.s.strip()) for n in self.nodelist
        )
        row_bodies: list[str] | None = None
        if has_inner:
            row_bodies = []
            for i, row in enumerate(rows):
                row_ctx = {
                    "row": row,
                    "row_index": i,
                    "forloop": {
                        "counter": i + 1,
                        "counter0": i,
                        "first": i == 0,
                        "last": i == len(rows) - 1,
                    },
                }
                with context.push(**row_ctx):
                    row_bodies.append(self.nodelist.render(context))
        return mark_safe(FormArrayHandler().render_kwargs(kw, rows, row_bodies))


@register.tag("form_array")
def do_form_array(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endform_array",))
    parser.delete_first_token()
    return FormArrayNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Scroll Spy
# ---------------------------------------------------------------------------


class ScrollSpyNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        sections = kw.get("sections", [])
        active = kw.get("active", "")
        active_event = kw.get("active_event", "section_changed")
        offset = kw.get("offset", "0px")
        custom_class = kw.get("class", "")

        e_event = escape(str(active_event))
        e_offset = escape(str(offset))
        e_class = escape(str(custom_class))

        if not isinstance(sections, list):
            sections = []

        sections_json = escape(_json.dumps(sections))

        classes = ["dj-scroll-spy"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        nav_items = []
        for section in sections:
            if isinstance(section, dict):
                s_id = section.get("id", "")
                s_label = section.get("label", s_id)
            else:
                s_id = str(section)
                s_label = s_id
            e_id = attr_text(s_id)  # only in href="#..." / data-section= (#3904)
            e_label = conditional_escape(str(s_label))
            active_cls = " dj-scroll-spy__item--active" if str(s_id) == str(active) else ""
            nav_items.append(
                f'<a href="#{e_id}" '
                f'class="dj-scroll-spy__item{active_cls}" '
                f'data-section="{e_id}">{e_label}</a>'
            )

        return mark_safe(
            f'<nav class="{class_str}" dj-hook="ScrollSpy" '
            f'data-sections="{sections_json}" '
            f'data-event="{e_event}" data-offset="{e_offset}" '
            f'role="navigation" aria-label="Section navigation">'
            f"{''.join(nav_items)}</nav>"
        )


@register.tag("scroll_spy")
def do_scroll_spy(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ScrollSpyNode(kwargs)


# ---------------------------------------------------------------------------
# Page Alert / Banner
# ---------------------------------------------------------------------------


class PageAlertNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        alert_type = kw.get("variant", kw.get("type", "info"))
        dismissible = kw.get("dismissible", False)
        dismiss_event = kw.get("dismiss_event", "dismiss_alert")
        icon = kw.get("icon", "")
        custom_class = kw.get("class", "")

        e_type = escape(str(alert_type))
        e_class = escape(str(custom_class))

        classes = ["dj-page-alert", f"dj-page-alert--{e_type}"]
        if dismissible:
            classes.append("dj-page-alert--dismissible")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        content = self.nodelist.render(context)

        icon_html = ""
        if icon:
            icon_html = f'<span class="dj-page-alert__icon">{conditional_escape(str(icon))}</span>'

        dismiss_html = ""
        # ``dismiss_event=None`` (or ``False``, ``""``) is the off state (#4134);
        # ``component_id=`` names which ``Alert`` the button drives.
        if dismissible and not _off(dismiss_event):
            e_dismiss = escape(str(dismiss_event))
            dismiss_html = (
                f'<button class="dj-page-alert__dismiss" '
                f'dj-click="{e_dismiss}"{_cid(kw.get("component_id"))} '
                f'aria-label="Dismiss">&times;</button>'
            )

        return mark_safe(
            f'<div class="{class_str}" role="alert">'
            f"{icon_html}"
            f'<span class="dj-page-alert__message">{content}</span>'
            f"{dismiss_html}</div>"
        )


@register.tag("page_alert")
def do_page_alert(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endpage_alert",))
    parser.delete_first_token()
    return PageAlertNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Dropdown Menu
# ---------------------------------------------------------------------------


_MENU_DIVIDER = '<hr class="dj-dropdown-menu__divider" role="separator">'


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.lower() not in ("", "false", "0", "none")
    return bool(value)


def render_menu_item(item: Any, event_attrs: Any = None) -> str:
    """Markup for one dropdown-menu entry, shared by every dropdown renderer.

    ``item`` is a dict (an ``items=`` entry or a ``{% menu_item %}``'s
    arguments). Keys:

    * ``label``, ``icon`` (decorative: ``aria-hidden``), ``danger``, ``disabled``;
    * ``event`` (+ optional ``value``) sends ``dj-click``;
    * ``href`` renders a link (``role="menuitem"``; unsafe schemes become ``#``);
    * ``type="checkbox"`` / ``type="radio"`` with ``checked`` renders a
      ``menuitemcheckbox`` / ``menuitemradio`` with ``aria-checked``
      (``checked`` alone implies a checkbox);
    * ``divider`` renders a separator; ``heading`` a group label.

    ``event_attrs(event, value)`` overrides how the event attributes are
    written (the component class routes them to its component).
    """
    if not isinstance(item, dict):
        return ""
    if _truthy(item.get("divider")):
        return _MENU_DIVIDER
    if item.get("heading"):
        return (
            f'<div class="dj-dropdown-menu__heading" role="presentation">'
            f"{conditional_escape(str(item['heading']))}</div>"
        )

    disabled = _truthy(item.get("disabled"))
    item_cls = "dj-dropdown-menu__item"
    if _truthy(item.get("danger")):
        item_cls += " dj-dropdown-menu__item--danger"
    if disabled:
        item_cls += " dj-dropdown-menu__item--disabled"

    kind = str(item.get("type", "") or "").lower()
    if kind not in ("checkbox", "radio") and "checked" in item:
        kind = "checkbox"
    checked_attr = ""
    check_html = ""
    if kind in ("checkbox", "radio"):
        role = "menuitemradio" if kind == "radio" else "menuitemcheckbox"
        checked = _truthy(item.get("checked"))
        checked_attr = f' aria-checked="{"true" if checked else "false"}"'
        check_html = (
            f'<span class="dj-dropdown-menu__check" aria-hidden="true">'
            f"{'&#10003;' if checked else ''}</span>"
        )
    else:
        role = "menuitem"

    icon_html = ""
    if item.get("icon"):
        icon_html = (
            f'<span class="dj-dropdown-menu__icon" aria-hidden="true">'
            f"{conditional_escape(str(item['icon']))}</span>"
        )
    e_label = conditional_escape(str(item.get("label", "")))
    inner = f"{check_html}{icon_html}{e_label}"

    if item.get("href") and not disabled:
        return (
            f'<a class="{item_cls}" role="{role}" href="{data_url_attr(item["href"])}"'
            f"{checked_attr}>{inner}</a>"
        )

    event = str(item.get("event", "") or "")
    value = item.get("value")
    if event_attrs is not None:
        ea = event_attrs(event, value) if event else ""
        event_attr = f" {ea}" if ea else ""
    else:
        event_attr = f' dj-click="{escape(event)}"' if event else ""
        if event and value is not None and value != "":
            event_attr += f' dj-value-value="{escape(str(value))}"'
    disabled_attr = ' aria-disabled="true" disabled' if disabled else ""
    return (
        f'<button type="button" class="{item_cls}" role="{role}"{checked_attr}'
        f"{event_attr}{disabled_attr}>{inner}</button>"
    )


def render_dropdown_menu(kw: Any, content: Any = "") -> SafeString:
    """Markup for ``{% dropdown_menu %}``, shared by the Django tag and the Rust handler.

    ``content`` is the rendered block body: ``{% menu_item %}`` /
    ``{% menu_divider %}`` children and any other markup (a status line, a
    form), kept as written. When the body is empty, ``items=`` is used.
    """
    label = kw.get("label", "Menu")
    items = kw.get("items", [])
    is_open = _truthy(kw.get("open", False))
    toggle_event = kw.get("toggle_event", "toggle_menu")
    align = kw.get("align", "left")
    custom_class = kw.get("class", "")

    e_label = conditional_escape(str(label))
    e_toggle = escape(str(toggle_event))

    classes = ["dj-dropdown-menu"]
    if is_open:
        classes.append("dj-dropdown-menu--open")
    if custom_class:
        classes.append(escape(str(custom_class)))
    class_str = " ".join(classes)
    open_attr = " data-open" if is_open else ""

    # ``component_id=`` names which ``Dropdown`` the trigger drives (#4134); the items
    # send the application's own events, so they have none.
    trigger = (
        f'<button type="button" class="dj-dropdown-menu__trigger" '
        f'dj-click="{e_toggle}"{_cid(kw.get("component_id"))} '
        f'aria-expanded="{"true" if is_open else "false"}" '
        f'aria-haspopup="menu">{e_label}</button>'
    )
    if not is_open:
        return mark_safe(f'<div class="{class_str}">{trigger}</div>')

    body = str(content or "")
    if not body.strip():
        body = "".join(
            render_menu_item(item) for item in (items if isinstance(items, list) else [])
        )
    menu = (
        f'<div class="dj-dropdown-menu__content dj-dropdown-menu--{escape(str(align))}" '
        f'role="menu">{body}</div>'
    )
    return mark_safe(f'<div class="{class_str}"{open_attr}>{trigger}{menu}</div>')


class DropdownMenuNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        content = self.nodelist.render(context) if _truthy(kw.get("open", False)) else ""
        return render_dropdown_menu(kw, content)


class MenuItemNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        return mark_safe(render_menu_item(kw))


class MenuDividerNode(template.Node):
    def render(self, context: Any) -> SafeString:
        return mark_safe(_MENU_DIVIDER)


@register.tag("dropdown_menu")
def do_dropdown_menu(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("enddropdown_menu",))
    parser.delete_first_token()
    return DropdownMenuNode(nodelist, kwargs)


@register.tag("menu_item")
def do_menu_item(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return MenuItemNode(kwargs)


@register.tag("menu_divider")
def do_menu_divider(parser: Any, token: Any) -> template.Node:
    return MenuDividerNode()


# ---------------------------------------------------------------------------
# Meter / Stacked Progress
# ---------------------------------------------------------------------------


class MeterNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        segments = kw.get("segments", [])
        total = kw.get("total", 100)
        label = kw.get("label", "")
        show_legend = kw.get("show_legend", True)
        custom_class = kw.get("class", "")

        e_class = escape(str(custom_class))

        classes = ["dj-meter"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        try:
            total = int(total)
        except (ValueError, TypeError):
            total = 100

        if not isinstance(segments, list):
            segments = []

        label_html = ""
        if label:
            label_html = f'<div class="dj-meter__label">{conditional_escape(str(label))}</div>'

        bar_parts = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            val = seg.get("value", 0)
            try:
                val = float(val)
            except (ValueError, TypeError):
                val = 0
            if total > 0:
                pct = min(100, max(0, (val / total) * 100))
            else:
                pct = 0
            seg_label = attr_text(seg.get("label", ""))  # only in aria-label= (#3904)
            # The width is a class, as `{% progress %}` draws it (#3969, #3979). A
            # segment's own colour has no class to stand for it: a `data-dj-style-*`
            # the client applies, and only when one is given (#3979).
            style_attr = style_attrs(background_color=seg.get("color"), css="background:{}")
            bar_parts.append(
                f'<div class="dj-meter__segment dj-progress-w-{round(pct)}"{style_attr} '
                f'role="meter" aria-valuenow="{int(val)}" '
                f'aria-valuemin="0" aria-valuemax="{total}" '
                f'aria-label="{seg_label}"></div>'
            )

        bar = f'<div class="dj-meter__bar">{"".join(bar_parts)}</div>'

        legend_html = ""
        if show_legend and segments:
            legend_items = []
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                seg_label = conditional_escape(str(seg.get("label", "")))
                val = conditional_escape(seg.get("value", 0))
                # No `style` attribute at all; nothing without a colour (#3979).
                swatch_style = style_attrs(background_color=seg.get("color"), css="background:{}")
                legend_items.append(
                    f'<div class="dj-meter__legend-item">'
                    f'<span class="dj-meter__legend-swatch"{swatch_style}></span>'
                    f'<span class="dj-meter__legend-label">{seg_label}</span>'
                    f'<span class="dj-meter__legend-value">{val}</span></div>'
                )
            legend_html = f'<div class="dj-meter__legend">{"".join(legend_items)}</div>'

        return mark_safe(f'<div class="{class_str}">{label_html}{bar}{legend_html}</div>')


@register.tag("meter")
def do_meter(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return MeterNode(kwargs)


# ---------------------------------------------------------------------------
# Export Dialog
# ---------------------------------------------------------------------------


class ExportDialogNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        formats = kw.get("formats", [])
        columns = kw.get("columns", [])
        event = kw.get("event", "export")
        is_open = kw.get("open", False)
        close_event = kw.get("close_event", "close_export")
        selected_format = kw.get("selected_format", "")
        title = kw.get("title", "Export Data")
        custom_class = kw.get("class", "")

        if not is_open:
            return ""

        e_title = conditional_escape(str(title))
        e_event = escape(str(event))
        e_close = escape(str(close_event))
        e_class = escape(str(custom_class))
        # ``component_id=`` names which ``ExportDialog`` the close controls drive (#4134);
        # the Export button sends the application's own event, so it has none.
        cid_attr = _cid(kw.get("component_id"))
        # ``close_event=None`` (or ``False``, ``""``) is the off state (#4134): no scrim
        # click, no × and no Cancel.
        closable = not _off(close_event)

        classes = ["dj-export-dialog"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        if not isinstance(formats, list):
            formats = []
        if not isinstance(columns, list):
            columns = []

        if not selected_format and formats:
            selected_format = formats[0]

        format_options = []
        for fmt in formats:
            e_fmt = conditional_escape(str(fmt))
            a_fmt = attr_text(fmt)  # the value= attribute; e_fmt stays the text (#3904)
            checked = " checked" if str(fmt) == str(selected_format) else ""
            format_options.append(
                f'<label class="dj-export-dialog__format">'
                f'<input type="radio" name="export_format" value="{a_fmt}"{checked}>'
                f'<span class="dj-export-dialog__format-label">{e_fmt.upper()}</span></label>'
            )
        format_section = (
            f'<div class="dj-export-dialog__formats">'
            f'<h4 class="dj-export-dialog__section-title">Format</h4>'
            f"{''.join(format_options)}</div>"
        )

        col_options = []
        for col in columns:
            if not isinstance(col, dict):
                continue
            e_id = attr_text(col.get("id", ""))  # only in value= (#3904)
            e_label = conditional_escape(str(col.get("label", "")))
            checked = " checked" if col.get("checked", True) else ""
            col_options.append(
                f'<label class="dj-export-dialog__column">'
                f'<input type="checkbox" name="export_col" value="{e_id}"{checked}>'
                f"<span>{e_label}</span></label>"
            )
        col_section = (
            f'<div class="dj-export-dialog__columns">'
            f'<h4 class="dj-export-dialog__section-title">Columns</h4>'
            f"{''.join(col_options)}</div>"
        )

        scrim_click = f' dj-click="{e_close}"{cid_attr}' if closable else ""
        close_btn = (
            f'<button class="dj-export-dialog__close" dj-click="{e_close}"{cid_attr}>&times;</button>'
            if closable
            else ""
        )
        cancel_btn = (
            f'<button class="dj-export-dialog__cancel" dj-click="{e_close}"{cid_attr}>Cancel</button>'
            if closable
            else ""
        )
        return mark_safe(
            f'<div class="dj-export-dialog__backdrop">'
            f'<div class="dj-scrim"{scrim_click}></div>'
            f'<div class="{class_str}">'
            f'<div class="dj-export-dialog__header">'
            f"<h3>{e_title}</h3>"
            f"{close_btn}</div>"
            f'<div class="dj-export-dialog__body">{format_section}{col_section}</div>'
            f'<div class="dj-export-dialog__footer">'
            f"{cancel_btn}"
            f'<button class="dj-export-dialog__submit" dj-click="{e_event}">Export</button>'
            f"</div></div></div>"
        )


@register.tag("export_dialog")
def do_export_dialog(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ExportDialogNode(kwargs)


# ---------------------------------------------------------------------------
# Import Wizard
# ---------------------------------------------------------------------------


class ImportWizardNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        accepted_formats = kw.get("accepted_formats", ".csv")
        model_fields = kw.get("model_fields", [])
        event = kw.get("event", "import_data")
        step = kw.get("step", "upload")
        upload_event = kw.get("upload_event", "upload_file")
        custom_class = kw.get("class", "")

        e_event = escape(str(event))
        e_formats = conditional_escape(str(accepted_formats))
        a_formats = escape(str(accepted_formats))
        e_class = escape(str(custom_class))

        classes = ["dj-import-wizard"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        if not isinstance(model_fields, list):
            model_fields = []

        steps = ["upload", "map", "preview"]
        step_labels = {"upload": "Upload", "map": "Map Fields", "preview": "Preview"}
        active_idx = steps.index(step) if step in steps else 0

        step_items = []
        for i, s in enumerate(steps):
            step_cls = "dj-import-wizard__step"
            if i < active_idx:
                step_cls += " dj-import-wizard__step--completed"
            elif i == active_idx:
                step_cls += " dj-import-wizard__step--active"
            step_items.append(
                f'<div class="{step_cls}">'
                f'<span class="dj-import-wizard__step-number">{i + 1}</span>'
                f'<span class="dj-import-wizard__step-label">'
                f"{step_labels[s]}</span></div>"
            )
        nav = f'<div class="dj-import-wizard__nav">{"".join(step_items)}</div>'

        if step == "upload":
            e_upload = escape(str(upload_event))
            body = (
                f'<div class="dj-import-wizard__upload">'
                f'<div class="dj-import-wizard__dropzone">'
                f"<p>Drag &amp; drop or click to upload</p>"
                f'<input type="file" accept="{a_formats}" '
                f'class="dj-import-wizard__file-input" dj-change="{e_upload}">'
                f'<p class="dj-import-wizard__formats">Accepted: {e_formats}</p>'
                f"</div></div>"
            )
        elif step == "map":
            field_rows = []
            for field in model_fields:
                if not isinstance(field, dict):
                    continue
                e_id = attr_text(field.get("id", ""))  # only in name= (#3904)
                e_label = conditional_escape(str(field.get("label", "")))
                field_rows.append(
                    f'<div class="dj-import-wizard__field-row">'
                    f'<span class="dj-import-wizard__field-label">{e_label}</span>'
                    f'<select class="dj-import-wizard__field-select" name="map_{e_id}">'
                    f'<option value="">-- Skip --</option></select></div>'
                )
            body = f'<div class="dj-import-wizard__mapping">{"".join(field_rows)}</div>'
        else:
            body = (
                f'<div class="dj-import-wizard__preview">'
                f"<p>Preview your data before importing.</p>"
                f'<button class="dj-import-wizard__import-btn" '
                f'dj-click="{e_event}">Import</button></div>'
            )

        return mark_safe(f'<div class="{class_str}">{nav}{body}</div>')


@register.tag("import_wizard")
def do_import_wizard(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ImportWizardNode(kwargs)


# ---------------------------------------------------------------------------
# Audit Log Table
# ---------------------------------------------------------------------------


class AuditLogNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        entries = kw.get("entries", [])
        stream_event = kw.get("stream_event", "")
        columns = kw.get("columns", ["timestamp", "user", "action", "resource", "detail"])
        custom_class = kw.get("class", "")

        e_class = escape(str(custom_class))

        classes = ["dj-audit-log"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        if not isinstance(entries, list):
            entries = []
        if not isinstance(columns, list):
            columns = ["timestamp", "user", "action", "resource", "detail"]

        stream_attr = ""
        if stream_event:
            e_stream = escape(str(stream_event))
            stream_attr = f' data-stream-event="{e_stream}"'

        col_labels = {
            "timestamp": "Timestamp",
            "user": "User",
            "action": "Action",
            "resource": "Resource",
            "detail": "Detail",
        }

        headers = []
        for col in columns:
            label = conditional_escape(col_labels.get(col, col.title()))
            headers.append(f'<th class="dj-audit-log__th">{label}</th>')
        thead = f"<thead><tr>{''.join(headers)}</tr></thead>"

        rows = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cells = []
            for col in columns:
                val = conditional_escape(str(entry.get(col, "")))
                # a column name and an action value land in a ``class=`` attribute (#3904)
                cell_cls = f"dj-audit-log__td dj-audit-log__td--{attr_text(col)}"
                if col == "action":
                    cell_cls += f" dj-audit-log__action--{attr_text(entry.get('action', ''))}"
                cells.append(f'<td class="{cell_cls}">{val}</td>')
            rows.append(f'<tr class="dj-audit-log__row">{"".join(cells)}</tr>')

        if rows:
            tbody = f"<tbody>{''.join(rows)}</tbody>"
        else:
            col_count = len(columns)
            tbody = (
                f'<tbody><tr><td colspan="{col_count}" '
                f'class="dj-audit-log__empty">No entries</td></tr></tbody>'
            )

        return mark_safe(
            f'<div class="{class_str}"{stream_attr}>'
            f'<table class="dj-audit-log__table">{thead}{tbody}</table></div>'
        )


@register.tag("audit_log")
def do_audit_log(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return AuditLogNode(kwargs)


# ---------------------------------------------------------------------------
# Error Boundary
# ---------------------------------------------------------------------------


class ErrorBoundaryNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        fallback = kw.get("fallback", "Something went wrong")
        retry_event = kw.get("retry_event", "")
        custom_class = kw.get("class", "")

        e_fallback = conditional_escape(str(fallback))
        e_class = escape(str(custom_class))

        classes = ["dj-error-boundary"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        try:
            content = self.nodelist.render(context)
        except Exception:
            classes.append("dj-error-boundary--error")
            class_str = " ".join(classes)
            retry_html = ""
            if retry_event:
                e_retry = escape(str(retry_event))
                retry_html = (
                    f'<button class="dj-error-boundary__retry" dj-click="{e_retry}">Retry</button>'
                )
            return mark_safe(
                f'<div class="{class_str}" role="alert">'
                f'<div class="dj-error-boundary__fallback">'
                f'<p class="dj-error-boundary__message">{e_fallback}</p>'
                f"{retry_html}</div></div>"
            )

        return mark_safe(f'<div class="{class_str}">{content}</div>')


@register.tag("error_boundary")
def do_error_boundary(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("enderror_boundary",))
    parser.delete_first_token()
    return ErrorBoundaryNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Sortable List
# ---------------------------------------------------------------------------


class SortableListNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        items = kw.get("items", [])
        move_event = kw.get("move_event", "reorder")
        handle = kw.get("handle", True)
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")

        e_event = escape(str(move_event))
        e_class = escape(str(custom_class))

        classes = ["dj-sortable-list"]
        if disabled:
            classes.append("dj-sortable-list--disabled")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        if not isinstance(items, list):
            items = []

        keyed = _unique_ids(items)
        items_html = []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = attr_text(item.get("id", ""))  # only in data-id= / data-key= (#3904)
            key_attr = f' data-key="{item_id}"' if keyed else ""
            label = conditional_escape(str(item.get("label", "")))
            handle_html = (
                '<span class="dj-sortable-list__handle" aria-hidden="true">&#x2630;</span> '
                if handle
                else ""
            )
            drag_attr = ' draggable="true"' if not disabled else ""
            items_html.append(
                f'<li class="dj-sortable-list__item" data-id="{item_id}"{key_attr}{drag_attr} '
                f'role="listitem">'
                f"{handle_html}"
                f'<span class="dj-sortable-list__label">{label}</span></li>'
            )

        disabled_attr = ' data-disabled="true"' if disabled else ""

        return mark_safe(
            f'<ul class="{class_str}" dj-hook="SortableList" '
            f'data-move-event="{e_event}" '
            f'role="list"{disabled_attr}>{"".join(items_html)}</ul>'
        )


@register.tag("sortable_list")
def do_sortable_list(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return SortableListNode(kwargs)


# ---------------------------------------------------------------------------
# Sortable Grid
# ---------------------------------------------------------------------------


class SortableGridNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        items = kw.get("items", [])
        columns = kw.get("columns", 3)
        move_event = kw.get("move_event", "reorder")
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")

        e_event = escape(str(move_event))
        e_class = escape(str(custom_class))

        classes = ["dj-sortable-grid"]
        if disabled:
            classes.append("dj-sortable-grid--disabled")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        if not isinstance(items, list):
            items = []

        try:
            cols = int(columns)
        except (ValueError, TypeError):
            cols = 3

        keyed = _unique_ids(items)
        items_html = []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = attr_text(item.get("id", ""))  # only in data-id= / data-key=
            key_attr = f' data-key="{item_id}"' if keyed else ""
            label = conditional_escape(str(item.get("label", "")))
            thumbnail = item.get("thumbnail", "")
            thumb_html = ""
            if thumbnail:
                e_thumb = data_url_attr(thumbnail, image=True)
                thumb_html = (
                    f'<img class="dj-sortable-grid__thumb" '
                    f'src="{e_thumb}" alt="{attr_text(item.get("label", ""))}" loading="lazy">'
                )
            drag_attr = ' draggable="true"' if not disabled else ""
            items_html.append(
                f'<div class="dj-sortable-grid__item" data-id="{item_id}"{key_attr}{drag_attr}>'
                f"{thumb_html}"
                f'<span class="dj-sortable-grid__label">{label}</span></div>'
            )

        disabled_attr = ' data-disabled="true"' if disabled else ""
        style = style_attrs(
            grid_template_columns=f"repeat({cols},1fr)",
            gap=style_value("gap", kw.get("gap", "0.75rem")) or "0.75rem",
        )

        return mark_safe(
            f'<div class="{class_str}" dj-hook="SortableGrid" '
            f'data-move-event="{e_event}" data-columns="{cols}"'
            f'{style} role="grid"{disabled_attr}>{"".join(items_html)}</div>'
        )


@register.tag("sortable_grid")
def do_sortable_grid(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return SortableGridNode(kwargs)


# ---------------------------------------------------------------------------
# Image Cropper
# ---------------------------------------------------------------------------


class ImageCropperNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        src = kw.get("src", "")
        crop_event = kw.get("crop_event", "save_crop")
        aspect_ratio = kw.get("aspect_ratio", "")
        min_width = kw.get("min_width", 50)
        min_height = kw.get("min_height", 50)
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")

        e_src = data_url_attr(src, image=True)
        e_event = escape(str(crop_event))
        e_class = escape(str(custom_class))

        classes = ["dj-image-cropper"]
        if disabled:
            classes.append("dj-image-cropper--disabled")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        ratio_attr = ""
        if aspect_ratio:
            e_ratio = escape(str(aspect_ratio))
            ratio_attr = f' data-aspect-ratio="{e_ratio}"'

        try:
            min_w = int(min_width)
        except (ValueError, TypeError):
            min_w = 50
        try:
            min_h = int(min_height)
        except (ValueError, TypeError):
            min_h = 50

        from djust.components.components.image_cropper import cropper_extras

        extras = cropper_extras()
        e_alt = escape(str(kw.get("alt", "Image to crop")))

        return mark_safe(
            f'<div class="{class_str}" dj-hook="ImageCropper" '
            f'data-crop-event="{e_event}" '
            f'data-min-width="{min_w}" '
            f'data-min-height="{min_h}"{ratio_attr}>'
            f'<div class="dj-image-cropper__canvas">'
            f'<img class="dj-image-cropper__image" src="{e_src}" alt="{e_alt}" draggable="false">'
            f'<div class="dj-image-cropper__overlay"></div>'
            f'<div class="dj-image-cropper__selection"{extras.selection_attrs}>{extras.handles}</div>'
            f"</div>"
            f'<div class="dj-image-cropper__actions">'
            f'<button class="dj-image-cropper__crop-btn" type="button">Crop</button>'
            f'<button class="dj-image-cropper__reset-btn" type="button">Reset</button>'
            f"</div>"
            f"{extras.status}"
            f"</div>"
        )


@register.tag("image_cropper")
def do_image_cropper(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ImageCropperNode(kwargs)


# ---------------------------------------------------------------------------
# Signature Pad
# ---------------------------------------------------------------------------


class SignaturePadNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        name = kw.get("name", "signature")
        save_event = kw.get("save_event", "save_signature")
        width = kw.get("width", 400)
        height = kw.get("height", 200)
        pen_color = kw.get("pen_color", "#000000")
        pen_width = kw.get("pen_width", 2)
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")

        e_name = escape(str(name))
        e_event = escape(str(save_event))
        e_color = escape(str(pen_color))
        e_class = escape(str(custom_class))

        classes = ["dj-signature-pad"]
        if disabled:
            classes.append("dj-signature-pad--disabled")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        try:
            w = int(width)
        except (ValueError, TypeError):
            w = 400
        try:
            h = int(height)
        except (ValueError, TypeError):
            h = 200
        try:
            pw = int(pen_width)
        except (ValueError, TypeError):
            pw = 2

        disabled_attr = " disabled" if disabled else ""

        from djust.components.components.signature_pad import MAX_SEND_BYTES, pad_extras

        extras = pad_extras(
            kw.get("max_bytes", MAX_SEND_BYTES), kw.get("label"), kw.get("typed", True)
        )

        return mark_safe(
            f'<div class="{class_str}" dj-hook="SignaturePad" '
            f'data-save-event="{e_event}" '
            f'data-pen-color="{e_color}" '
            f'data-pen-width="{pw}"{extras.root}>'
            f'<canvas class="dj-signature-pad__canvas" '
            f'width="{w}" height="{h}"'
            f"{disabled_attr}{extras.canvas}></canvas>"
            f'<input type="hidden" name="{e_name}" class="dj-signature-pad__value">'
            f"{extras.typed}"
            f'<div class="dj-signature-pad__actions">'
            f'<button class="dj-signature-pad__clear-btn" type="button">Clear</button>'
            f"{extras.undo}{extras.toggle}"
            f'<button class="dj-signature-pad__save-btn" type="button"'
            f"{disabled_attr}>Save</button>"
            f"</div>"
            f"{extras.status}"
            f"</div>"
        )


@register.tag("signature_pad")
def do_signature_pad(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return SignaturePadNode(kwargs)


# ---------------------------------------------------------------------------
# Resizable Panel
# ---------------------------------------------------------------------------


def _blank_size(value: Any) -> bool:
    """Whether a resizable panel size was given as empty: left to the stylesheet (#4361)."""
    return isinstance(value, str) and value.strip() == ""


class ResizablePanelNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        direction = kw.get("direction", "horizontal")
        min_size = kw.get("min_size", "100px")
        max_size = kw.get("max_size", "none")
        initial_size = kw.get("initial_size", "50%")
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")
        resize_event = kw.get("resize_event", "")

        e_class = escape(str(custom_class))

        if direction not in ("horizontal", "vertical"):
            direction = "horizontal"

        classes = ["dj-resizable-panel", f"dj-resizable-panel--{direction}"]
        if disabled:
            classes.append("dj-resizable-panel--disabled")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        # An explicit empty ``initial_size`` / ``min_size`` leaves that size to the
        # page's stylesheet: no value is written for it (#4361).
        no_min = _blank_size(min_size)
        e_min = "none" if no_min else escape(safe_css_length(min_size, "100px"))
        e_max = escape(safe_css_length(max_size, "none"))

        content = self.nodelist.render(context)

        size_prop = "width" if direction == "horizontal" else "height"
        extent = {}
        if not _blank_size(initial_size):
            extent[size_prop] = style_value(size_prop, initial_size) or "50%"
        if not no_min:
            extent[f"min-{size_prop}"] = style_value(f"min-{size_prop}", min_size) or "100px"
        if e_max != "none":
            extent[f"max-{size_prop}"] = style_value(f"max-{size_prop}", max_size)
        style = style_attrs(extent)

        disabled_attr = ' data-disabled="true"' if disabled else ""
        event_attr = f' data-resize-event="{escape(str(resize_event))}"' if resize_event else ""

        return mark_safe(
            f'<div class="{class_str}" dj-hook="ResizablePanel" '
            f'data-direction="{direction}" '
            f'data-min-size="{e_min}" data-max-size="{e_max}"{event_attr}'
            f"{style}{disabled_attr}>"
            f'<div class="dj-resizable-panel__content">{content}</div>'
            f'<div class="dj-resizable-panel__handle" role="separator" '
            f'aria-orientation="{direction}" tabindex="0">'
            f'<span class="dj-resizable-panel__handle-bar"></span>'
            f"</div>"
            f"</div>"
        )


@register.tag("resizable_panel")
def do_resizable_panel(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endresizable_panel",))
    parser.delete_first_token()
    return ResizablePanelNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Image Lightbox
# ---------------------------------------------------------------------------


class LightboxNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        images = kw.get("images", [])
        active = kw.get("active", 0)
        is_open = kw.get("open", False)
        close_event = kw.get("close_event", "close_lightbox")
        navigate_event = kw.get("navigate_event", "lightbox_navigate")
        show_counter = kw.get("show_counter", True)
        custom_class = kw.get("class", "")

        if not is_open:
            return ""

        e_close = escape(str(close_event))
        e_nav = escape(str(navigate_event))
        e_class = escape(str(custom_class))
        # ``component_id=`` names which ``Lightbox`` the controls drive (#4134).
        cid_attr = _cid(kw.get("component_id"))
        # ``close_event=None`` (or ``False``, ``""``) is the off state (#4134).
        closable = not _off(close_event)

        classes = ["dj-lightbox"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        if not isinstance(images, list):
            images = []

        total = len(images)
        try:
            idx = int(active)
        except (ValueError, TypeError):
            idx = 0
        idx = max(0, min(idx, total - 1)) if total else 0

        # Current image
        img_html = ""
        caption_html = ""
        if images and 0 <= idx < total:
            img = images[idx]
            if isinstance(img, dict):
                e_src = data_url_attr(img.get("src", ""), image=True)
                e_alt = attr_text(img.get("alt", ""))  # only in alt=
                caption = img.get("caption", "")
                img_html = f'<img class="dj-lightbox__image" src="{e_src}" alt="{e_alt}">'
                if caption:
                    caption_html = (
                        f'<p class="dj-lightbox__caption">{conditional_escape(str(caption))}</p>'
                    )

        # Navigation
        prev_btn = (
            (
                f'<button class="dj-lightbox__prev" dj-click="{e_nav}" '
                f'dj-value-value="{idx - 1}"{cid_attr} aria-label="Previous">'
                f"&#8249;</button>"
            )
            if total > 1
            else ""
        )

        next_btn = (
            (
                f'<button class="dj-lightbox__next" dj-click="{e_nav}" '
                f'dj-value-value="{idx + 1}"{cid_attr} aria-label="Next">'
                f"&#8250;</button>"
            )
            if total > 1
            else ""
        )

        counter = ""
        if show_counter and total > 1:
            counter = f'<span class="dj-lightbox__counter">{idx + 1} of {total}</span>'

        close_data = f' data-close-event="{e_close}"' if closable else ""
        backdrop_click = f' dj-click="{e_close}"{cid_attr}' if closable else ""
        close_btn = (
            f'<button class="dj-lightbox__close" data-dj-close dj-click="{e_close}"{cid_attr} '
            f'aria-label="Close">&times;</button>'
            if closable
            else ""
        )
        return mark_safe(
            f'<div class="{class_str}" dj-hook="ImageLightbox"'
            f'{close_data} data-navigate-event="{e_nav}" '
            f'role="dialog" aria-modal="true">'
            f'<div class="dj-lightbox__backdrop"{backdrop_click}></div>'
            f"{close_btn}"
            f"{prev_btn}"
            f'<div class="dj-lightbox__stage">{img_html}{caption_html}</div>'
            f"{next_btn}"
            f"{counter}"
            f"</div>"
        )


@register.tag("lightbox")
def do_lightbox(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return LightboxNode(kwargs)


# ---------------------------------------------------------------------------
# Dashboard Grid
# ---------------------------------------------------------------------------


class DashboardGridNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        panels = kw.get("panels", [])
        columns = kw.get("columns", 4)
        row_height = kw.get("row_height", "200px")
        move_event = kw.get("move_event", "dashboard_move")
        resize_event = kw.get("resize_event", "dashboard_resize")
        custom_class = kw.get("class", "")

        e_move = escape(str(move_event))
        e_resize = escape(str(resize_event))
        e_class = escape(str(custom_class))

        classes = ["dj-dashboard-grid"]
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        try:
            cols = clamp_columns(columns)
        except (ValueError, TypeError):
            cols = 4

        if not isinstance(panels, list):
            panels = []

        # Render child content (for {% dashboard_grid %}...{% enddashboard_grid %} usage)
        child_content = self.nodelist.render(context) if self.nodelist else ""

        panels_html = []
        for panel in panels:
            if not isinstance(panel, dict):
                continue
            pid = attr_text(panel.get("id", ""))  # only in data-panel-id= (#3904)
            title = conditional_escape(str(panel.get("title", "")))
            content = conditional_escape(panel.get("content", ""))

            def _whole(key: str) -> int:
                try:
                    return int(panel.get(key, 1))
                except (ValueError, TypeError):
                    return 1

            col, row, w, h = clamp_cells(
                cols, _whole("col"), _whole("row"), _whole("width"), _whole("height")
            )

            cell = style_attrs(grid_column=f"{col}/span {w}", grid_row=f"{row}/span {h}")

            panels_html.append(
                f'<div class="dj-dashboard-grid__panel" data-panel-id="{pid}"'
                f'{cell} draggable="true">'
                f'<div class="dj-dashboard-grid__panel-header">'
                f'<span class="dj-dashboard-grid__panel-title">{title}</span>'
                f'<span class="dj-dashboard-grid__panel-drag" aria-hidden="true">&#x2630;</span>'
                f"</div>"
                f'<div class="dj-dashboard-grid__panel-body">{content}</div>'
                f'<div class="dj-dashboard-grid__panel-resize" role="separator"></div>'
                f"</div>"
            )

        grid_style = style_attrs(
            display="grid",
            grid_template_columns=f"repeat({cols},1fr)",
            grid_auto_rows=f"minmax({style_value('height', row_height) or '200px'},auto)",
            gap=style_value("gap", kw.get("gap", "1rem")) or "1rem",
        )

        inner = "".join(panels_html) + child_content

        return mark_safe(
            f'<div class="{class_str}" dj-hook="DashboardGrid" '
            f'data-move-event="{e_move}" data-resize-event="{e_resize}" '
            f'data-columns="{cols}"{grid_style}>{inner}</div>'
        )


@register.tag("dashboard_grid")
def do_dashboard_grid(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("enddashboard_grid",))
    parser.delete_first_token()
    return DashboardGridNode(nodelist, kwargs)
