"""Part of ``djust.components.templatetags.djust_components``."""

from __future__ import annotations

from typing import Any
from django.utils.safestring import SafeString
from djust.components.utils import component_id_attr as _cid
from djust.components.utils import _exact_str
from djust.components.utils import event_is_off as _off
from djust.components.templatetags._registry import _parse_kv_args
import re as _re
from djust.components.templatetags._registry import _resolve
from djust.components.utils import attr_text
from django.utils.html import conditional_escape
from django.utils.html import escape
from django.utils.html import format_html
from django.utils.html import format_html_join
import itertools
from django.utils.safestring import mark_safe
import math
from djust.components.templatetags._registry import register
from djust.components.utils import safe_url
from django import template
from urllib.parse import urlencode
from djust.components._alias_deprecation import warn_alias
from djust.components.templatetags._core_helpers import (
    _from_bound_field,
    _handler_operands,
    _render_id,
    _truthy_flag,
    field_aria_attrs,
)


# ---------------------------------------------------------------------------
# 1. Modal
# ---------------------------------------------------------------------------


# Placed by {% modal_description %}; render_modal swaps it for the id.
#
# render_modal finds the block in the already-rendered body, so what it looks for must be
# something no ESCAPED variable can spell. A marker of plain characters (the old
# ' data-dj-modal-description') survives escaping, so text inside an attribute value earlier in
# the body could take the replacement - which carries a raw '"' - and break out of the value.
# '<' is always escaped in variable output, so a marker that starts with one can only have been
# written by this module (or by a template author who marks their own text safe).
_MODAL_DESCRIPTION_MARKER = "<!--dj-modal-description-->"
_MODAL_DESCRIPTION_OPEN = '<div class="dj-modal__description">'


def render_modal_description(content: Any) -> SafeString:
    """Markup for ``{% modal_description %}``: the body of a modal's
    description, which the enclosing ``{% modal %}`` names in
    ``aria-describedby``."""
    return mark_safe(f"{_MODAL_DESCRIPTION_MARKER}{_MODAL_DESCRIPTION_OPEN}{content}</div>")


def render_modal(kw: Any, content: Any) -> SafeString:
    """Markup for an open ``{% modal %}``, shared by the Django tag and the Rust handler.

    ``native=True`` renders a ``<dialog>`` opened with ``showModal()`` instead
    of the positioned ``<div>``: top layer, inert page, native Escape.

    ``role="alertdialog"`` (default ``dialog``) for a dialog that needs an
    answer; ``description=`` renders a description paragraph that
    ``aria-describedby`` names, and ``describedby=`` adds ids of your own;
    ``close_button=False`` omits the × button (mark your own closing control
    ``data-dj-close`` to keep Escape-to-close on the ``<div>`` modal).
    ``heading_level`` (2-6, default 3) sets the title's heading element. A
    ``{% modal_description %}`` block in the body is a description with
    template markup: it gets the description id and ``aria-describedby``.

    ``kw`` holds the resolved tag arguments. The size class sits on the dialog,
    not on the full-screen backdrop, and the dialog carries ``role="dialog"``,
    ``aria-modal`` and an ``aria-labelledby`` derived from ``id`` (no
    randomness, so socket renders diff cleanly).
    """
    title = kw.get("title", "")
    size = kw.get("size", "md")  # sm, md, lg, xl
    close_event = kw.get("close_event", "close_modal")
    size_class = {
        "sm": "dj-modal--sm",
        "md": "dj-modal--md",
        "lg": "dj-modal--lg",
        "xl": "dj-modal--xl",
    }.get(str(size), "dj-modal--md")
    e_close_event = attr_text(close_event)
    e_title = conditional_escape(title)
    component_id = kw.get("component_id", "")
    cid_attr = f' data-component-id="{attr_text(component_id)}"' if component_id else ""
    # ARIA: derive a stable id for the title so aria-labelledby can
    # point at it. Derived deterministically from the existing `id`
    # kwarg (or "modal" default) → VDOM dj-id stable, no randomness.
    # The ids are kept as TEXT and escaped once, where each is written (#4009): the description's
    # ``id`` and the ``aria-describedby`` that names it must be the same value.
    raw_id = str(kw.get("id", "modal"))
    modal_id = attr_text(raw_id)
    title_id = f"{modal_id}-title"
    labelledby = f' aria-labelledby="{title_id}"' if title else ""
    role = "alertdialog" if str(kw.get("role", "")) == "alertdialog" else "dialog"
    try:
        level = int(kw.get("heading_level", 3))
    except (TypeError, ValueError):
        level = 3
    if not 2 <= level <= 6:
        level = 3
    description = kw.get("description", "")
    raw_desc_id = f"{raw_id}-desc"
    desc_id = attr_text(raw_desc_id)
    marked = f"{_MODAL_DESCRIPTION_MARKER}{_MODAL_DESCRIPTION_OPEN}"
    has_slot = not description and marked in str(content)
    if has_slot:
        # The {% modal_description %} block marked itself; give it the id.
        content = str(content).replace(
            marked, f'<div class="dj-modal__description" id="{desc_id}">', 1
        )
    # No marker may reach the page: a second block, a block beside a description=, or a block
    # outside any modal leaves it behind otherwise.
    content = str(content).replace(_MODAL_DESCRIPTION_MARKER, "")
    described_ids = ([raw_desc_id] if description or has_slot else []) + str(
        kw.get("describedby", "") or ""
    ).split()
    describedby = (
        f' aria-describedby="{attr_text(" ".join(described_ids))}"' if described_ids else ""
    )
    description_html = (
        f'<p class="dj-modal__description" id="{desc_id}">{conditional_escape(description)}</p>'
        if description
        else ""
    )
    # ``close_event=None`` (or ``False``, ``""``) is the off state (#4134): no × and no
    # backdrop click, so nothing sends an event no handler answers.
    closable = not _off(close_event)
    close_html = (
        f'<button class="dj-modal__close" aria-label="Close" dj-click="{e_close_event}"{cid_attr}>&times;</button>'
        if closable and _truthy_flag(kw.get("close_button", True))
        else ""
    )

    if _truthy_flag(kw.get("native", False)):
        # A native <dialog>: the client opens it with showModal()
        # (35-dj-dialog.ts), which gives it the top layer, makes the rest of
        # the page inert and closes it on Escape. A close from the browser
        # (Escape) sends close_event back to the server through
        # dj-dialog-close-event. The focus trap and return focus come from
        # the keyboard-nav module, as for the <div> modal.
        # <dialog> is a dialog already; only an alertdialog needs the role.
        role_attr = ' role="alertdialog"' if role == "alertdialog" else ""
        # Without a close control the browser must not close it either (#4134):
        # the client refuses Escape and the backdrop click for a marked dialog.
        close_attr = (
            f' dj-dialog-close-event="{e_close_event}"' if closable else " dj-dialog-no-close"
        )
        return mark_safe(
            f'<dialog class="dj-modal {size_class} dj-modal--native" dj-dialog="open"'
            f"{close_attr}{role_attr}{labelledby}{describedby}{cid_attr}>"
            f'<div class="dj-modal__header">'
            f'<h{level} class="dj-modal__title" id="{title_id}">{e_title}</h{level}>'
            f"{close_html}"
            f"</div>"
            f'<div class="dj-modal__body">{description_html}{content}</div>'
            f"</dialog>"
        )

    scrim_click = f' dj-click="{e_close_event}"{cid_attr}' if closable else ""
    return mark_safe(f"""<div class="dj-modal-backdrop">
  <div class="dj-scrim"{scrim_click}></div>
  <div class="dj-modal {size_class}" role="{role}" aria-modal="true"{labelledby}{describedby}>
    <div class="dj-modal__header">
      <h{level} class="dj-modal__title" id="{title_id}">{e_title}</h{level}>
      {close_html}
    </div>
    <div class="dj-modal__body">{description_html}{content}</div>
  </div>
</div>""")


class ModalNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        if not kw.get("open", False):
            return ""
        return render_modal(kw, self.nodelist.render(context))


class ModalDescriptionNode(template.Node):
    def __init__(self, nodelist: Any) -> None:
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        return render_modal_description(self.nodelist.render(context))


@register.tag("modal_description")
def do_modal_description(parser: Any, token: Any) -> template.Node:
    """``{% modal_description %}...{% endmodal_description %}`` inside ``{% modal %}``."""
    nodelist = parser.parse(("endmodal_description",))
    parser.delete_first_token()
    return ModalDescriptionNode(nodelist)


@register.tag("modal")
def do_modal(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endmodal",))
    parser.delete_first_token()
    return ModalNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 2. Tabs
# ---------------------------------------------------------------------------


class TabNode(template.Node):
    """A single tab pane."""

    def __init__(self, tab_id: Any, label: Any, icon: Any, nodelist: Any) -> None:
        self.tab_id = tab_id
        self.label = label
        self.icon = icon
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        found = context.get(_TABS_FOUND)
        if not isinstance(found, _FoundTabs):
            return self.nodelist.render(context)
        # Drawn later, if it is the active tab, with the variables it has here: a
        # ``{% for %}`` reuses its scope for the next tab.
        values = {
            name: dict(value) if name == "forloop" and isinstance(value, dict) else value
            for name, value in context.flatten().items()
        }
        found.append(self.collected(context, values))
        return mark_safe("")

    def collected(
        self, context: Any, values: dict[str, Any]
    ) -> tuple[Any, Any, Any, Any, Any, bool]:
        """The tab as ``{% tabs %}`` lists it: id, label, icon, body, the body's variables, and
        whether autoescaping is on where the tab stands."""
        return (
            _resolve(self.tab_id, context),
            _resolve(self.label, context),
            _resolve(self.icon, context) if self.icon else "",
            self.nodelist,
            values,
            context.autoescape,
        )


#: Context name under which ``{% tabs %}`` collects its ``{% tab %}`` children.
_TABS_FOUND = "_djust_tabs_found"


class _FoundTabs(list):
    """The tabs one ``{% tabs %}`` collects. Its own type, so no other value under the name is
    taken for it."""


class TabsNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        tabs_id = kw.get("id", "tabs")
        active = kw.get("active", "")
        event = kw.get("event", "set_tab")
        # A URL query parameter: each tab is a `dj-patch` to `?<param>=<id>`,
        # and the view passes the parameter back as `active` from
        # `handle_params`, so Back/Forward and bookmarks select the tab.
        param = kw.get("param", "")
        label = kw.get("label", "")
        labelledby = kw.get("labelledby", "")

        # Collect the tabs, also those inside an ``{% if %}`` or ``{% for %}``. Nothing else in
        # the body is drawn.
        tabs = _FoundTabs()
        for node in self.nodelist:
            if isinstance(node, TabNode):
                tabs.append(node.collected(context, {}))
            elif not isinstance(node, TabsNode) and node.get_nodes_by_type(TabNode):
                with context.push({_TABS_FOUND: tabs}):
                    node.render(context)
        # Compared as text: a click sends the id back as text, whatever type it was.
        tab_ids = [str(tab[0]) for tab in tabs]
        active = "" if active is None else active
        if not active and str(active) not in tab_ids and tab_ids:
            active = tab_ids[0]
        active = str(active)

        component_id = kw.get("component_id", "")
        cid_attr = f' data-component-id="{escape(component_id)}"' if component_id else ""

        # ARIA: derive stable per-tab ids for the tab/tabpanel
        # aria-controls / aria-labelledby pairing. Derived deterministically
        # from the existing `id` kwarg + the tab id → VDOM dj-id stable.
        e_tabs_id = escape(tabs_id)

        # WAI-ARIA tabs: one Tab stop, the selected tab (roving tabindex; the
        # arrow keys move between tabs in 51-keyboard-nav.ts). When `active`
        # names no tab, the first tab is the stop, so the list stays reachable.
        stop = tab_ids.index(active) if active in tab_ids else 0

        # Build tab nav
        nav_items = []
        for index, (_id, label_text, icon, _body, _values, _escape) in enumerate(tabs):
            tid = tab_ids[index]
            is_active = tid == active
            active_cls = "dj-tab--active" if is_active else ""
            icon_html = (
                f'<span class="dj-tab__icon" aria-hidden="true">{conditional_escape(icon)}</span> '
                if icon
                else ""
            )
            e_tid = escape(tid)
            tab_el_id = f"{e_tabs_id}-tab-{e_tid}"
            panel_el_id = f"{e_tabs_id}-panel-{e_tid}"
            if param:
                query = urlencode({str(param): str(tid)})
                action = f'dj-patch="?{escape(query)}"'
            else:
                action = f'dj-click="{escape(event)}" dj-value-value="{e_tid}"'
            nav_items.append(
                f'<button class="dj-tab {active_cls}" role="tab" '
                f'id="{tab_el_id}" aria-controls="{panel_el_id}" '
                f'aria-selected="{"true" if is_active else "false"}" '
                f'tabindex="{"0" if index == stop else "-1"}" '
                f"{action}{cid_attr}>"
                f"{icon_html}{conditional_escape(label_text)}</button>"
            )

        name_attrs = ""
        if label:
            name_attrs += f' aria-label="{escape(label)}"'
        if labelledby:
            name_attrs += f' aria-labelledby="{escape(labelledby)}"'
        nav = f'<nav class="dj-tabs__nav" role="tablist"{name_attrs}>{"".join(nav_items)}</nav>'

        # Build active pane
        pane = ""
        for (_id, _label, _icon, body, values, autoescape), tid in zip(tabs, tab_ids):
            if tid == active:
                e_tid = escape(tid)
                tab_el_id = f"{e_tabs_id}-tab-{e_tid}"
                panel_el_id = f"{e_tabs_id}-panel-{e_tid}"
                # The enclosing ``{% tabs %}`` may be collecting too; this body is not its.
                outer_autoescape = context.autoescape
                with context.push({**values, _TABS_FOUND: None}):
                    context.autoescape = autoescape
                    try:
                        content = body.render(context)
                    finally:
                        context.autoescape = outer_autoescape
                pane = (
                    f'<div class="dj-tabs__pane" role="tabpanel" '
                    f'id="{panel_el_id}" aria-labelledby="{tab_el_id}">'
                    f"{content}</div>"
                )
                break

        return mark_safe(f'<div class="dj-tabs" id="{e_tabs_id}">{nav}{pane}</div>')


@register.tag("tabs")
def do_tabs(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endtabs",))
    parser.delete_first_token()
    return TabsNode(nodelist, kwargs)


@register.tag("tab")
def do_tab(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    tab_id = kwargs.get("id", "")
    label = kwargs.get("label", "")
    icon = kwargs.get("icon", "")
    nodelist = parser.parse(("endtab",))
    parser.delete_first_token()
    return TabNode(tab_id, label, icon, nodelist)


class AccordionItemNode(template.Node):
    """``{% accordion_item %}``: drawn by ``AccordionItemHandler`` (#4331), the one renderer."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import AccordionItemHandler

        content = self.nodelist.render(context)
        kw = _handler_operands(self.kwargs, context)
        return mark_safe(AccordionItemHandler().render_kwargs(kw, content))


class AccordionNode(template.Node):
    """``{% accordion %}``: drawn by ``AccordionHandler`` (#4331), the one renderer. The body is
    rendered whole, as the Rust engine hands it to the handler: the handler redraws the items it
    finds in it (parent ``active`` / ``event`` / ``component_id``) and keeps any other body."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        from djust.components.rust_handlers import AccordionHandler

        content = self.nodelist.render(context)
        kw = _handler_operands(self.kwargs, context)
        return mark_safe(AccordionHandler().render_kwargs(kw, content))


@register.tag("accordion")
def do_accordion(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endaccordion",))
    parser.delete_first_token()
    return AccordionNode(nodelist, kwargs)


@register.tag("accordion_item")
def do_accordion_item(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endaccordion_item",))
    parser.delete_first_token()
    return AccordionItemNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 4. Dropdown
# ---------------------------------------------------------------------------


class DropdownNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        dropdown_id = kw.get("id", "dropdown")
        label = kw.get("label", "Menu")
        is_open = kw.get("open", False)
        toggle_event = kw.get("toggle_event", "toggle_dropdown")
        variant = kw.get("variant", "default")

        content = self.nodelist.render(context)
        open_attr = " data-open" if is_open else ""
        variant_cls = f"dj-dropdown--{attr_text(variant)}"
        component_id = kw.get("component_id", "")
        cid_attr = f' data-component-id="{attr_text(component_id)}"' if component_id else ""

        # ARIA: pair the trigger with the menu via aria-controls; the
        # menu id is derived deterministically from the existing `id`
        # kwarg so VDOM dj-id stays stable.
        e_dropdown_id = attr_text(dropdown_id)
        menu_id = f"{e_dropdown_id}-menu"

        menu_html = ""
        if is_open:
            menu_html = f'<div class="dj-dropdown__menu" id="{menu_id}" role="menu">{content}</div>'

        return mark_safe(
            f'<div class="dj-dropdown {variant_cls}" id="{e_dropdown_id}"{open_attr}>'
            f'<button class="dj-dropdown__trigger" aria-haspopup="menu" '
            f'aria-expanded="{"true" if is_open else "false"}" '
            f'aria-controls="{menu_id}" '
            f'dj-click="{attr_text(toggle_event)}"{cid_attr}>{conditional_escape(label)}</button>'
            f"{menu_html}</div>"
        )


@register.tag("dropdown")
def do_dropdown(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("enddropdown",))
    parser.delete_first_token()
    return DropdownNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 5. Toast
# ---------------------------------------------------------------------------


@register.inclusion_tag("djust_components/toast.html")
def toast_container(
    toasts: Any, dismiss_event: Any = "dismiss_toast", component_id: Any = ""
) -> "dict[str, Any]":
    """Render a stack of toast notifications.

    Args:
        toasts: list of dicts with keys: id, type (success|error|warning|info), message
            (``toasts.toasts`` of a declared ``Toasts``)
        dismiss_event: djust event name for dismissing a toast; a declared ``Toasts``
            answers the default. ``None`` (or ``False``, ``""``) draws no dismiss
            button (#4134).
        component_id: the ``Toasts`` the dismiss buttons drive, when a view declares two
    """
    return {
        "toasts": toasts,
        "dismiss_event": None if _off(dismiss_event) else dismiss_event,
        "component_id": None if _off(component_id) else component_id,
    }


# ---------------------------------------------------------------------------
# 6. Tooltip
# ---------------------------------------------------------------------------


# No longer read: a tooltip's default tip id is derived from its arguments (``_stable_id``), so
# a LiveView re-render does not change it. Kept because the test-isolation reset and the parity
# harness still reset it.
_tooltip_id_counter = itertools.count(1)


class TooltipNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        text = kw.get("text", "")
        position = kw.get("position", "top")  # top, bottom, left, right
        content = self.nodelist.render(context)
        component_id = kw.get("component_id", "")
        cid_attr = f' data-component-id="{attr_text(component_id)}"' if component_id else ""

        # Derive a stable, escaped tip id. When the caller supplies a
        # component_id, anchor on it; otherwise derive it from the tooltip's
        # text, position and content, so a re-render keeps it (identical
        # tooltips in one render get -2, -3, ...: ``_render_id``).
        if component_id:
            tip_id = f"{attr_text(component_id)}-tip"
        else:
            tip_id = _render_id("dj-tooltip-tip", text, position, str(content), context=context)

        return mark_safe(
            f'<span class="dj-tooltip dj-tooltip--{attr_text(position)}"{cid_attr}'
            f' aria-describedby="{tip_id}">'
            f"{content}"
            f'<span class="dj-tooltip__text" id="{tip_id}" role="tooltip">'
            f"{conditional_escape(text)}</span>"
            f"</span>"
        )


@register.tag("tooltip")
def do_tooltip(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endtooltip",))
    parser.delete_first_token()
    return TooltipNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 7. Progress
# ---------------------------------------------------------------------------


@register.simple_tag
def progress(
    value: Any = 0,
    label: Any = "",
    size: Any = "md",
    color: Any = "primary",
    show_label: Any = True,
) -> str:
    """Render a progress bar.

    Args:
        value: 0-100
        label: text label
        size: sm, md, lg
        color: primary, success, warning, danger
        show_label: whether to show percentage
    """
    from djust.components.rust_handlers import render_progress

    return render_progress(value=value, label=label, size=size, color=color, show_label=show_label)


# ---------------------------------------------------------------------------
# 8. Badge
# ---------------------------------------------------------------------------


@register.simple_tag
def badge(
    label: Any = "", status: Any = "default", pulse: Any = False, sr_label: Any = None
) -> str:
    """Render a status badge.

    Styled by ``djust_components/components.css``, which ``{% theme_head %}``
    links (#3025): a pill on the theme tokens, tinted by status, with a
    coloured dot. The label stays on ``--foreground``. The classes it renders
    are ``dj-badge``, ``dj-badge--<status>``, ``dj-badge__dot``,
    ``dj-badge__dot--pulse`` and ``dj-badge__label``.

    Args:
        label: display text
        status: online, offline, warning, error, default
        pulse: whether the dot should animate
        sr_label: the screen-reader text written before the label, in place of
            ``Status: <status>``; ``""`` writes none (#4359). Without one, the
            ``DJUST_COMPONENTS_BADGE_SR_LABEL`` setting supplies it (#4379)
    """
    from djust.components.rust_handlers import render_badge

    params: dict[str, Any] = {"label": label, "status": status, "pulse": pulse}
    if sr_label is not None:
        params["sr_label"] = sr_label
    return render_badge(**params)


# ---------------------------------------------------------------------------
# 9. Card
# ---------------------------------------------------------------------------


class CardNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        title = kw.get("title", "")
        subtitle = kw.get("subtitle", "")
        variant = kw.get("variant", "default")  # default, outlined, elevated
        extra_class = kw.get("class", "")

        content = self.nodelist.render(context)

        header = ""
        if title:
            sub = (
                f'<p class="dj-card__subtitle">{conditional_escape(subtitle)}</p>'
                if subtitle
                else ""
            )
            header = f'<div class="dj-card__header"><h3 class="dj-card__title">{conditional_escape(title)}</h3>{sub}</div>'

        return mark_safe(
            f'<div class="dj-card dj-card--{attr_text(variant)} {attr_text(extra_class)}">'
            f"{header}"
            f'<div class="dj-card__body">{content}</div>'
            f"</div>"
        )


@register.tag("card")
def do_card(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endcard",))
    parser.delete_first_token()
    return CardNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 10. Table
# ---------------------------------------------------------------------------


@register.simple_tag
def data_table(
    rows: Any,
    columns: Any,
    sort_by: Any = "",
    sort_desc: Any = False,
    sort_event: Any = "on_table_sort",
    page: Any = 1,
    total_pages: Any = 1,
    prev_event: Any = "on_table_prev",
    next_event: Any = "on_table_next",
    selectable: Any = False,
    selected_rows: Any = None,
    select_event: Any = "on_table_select",
    row_key: Any = "id",
    search: Any = False,
    search_query: Any = "",
    search_event: Any = "on_table_search",
    search_debounce: Any = 300,
    filters: Any = None,
    filter_event: Any = "on_table_filter",
    loading: Any = False,
    empty_title: Any = "No data",
    empty_description: Any = "",
    empty_icon: Any = "",
    paginate: Any = False,
    page_event: Any = "on_table_page",
    striped: Any = False,
    compact: Any = False,
    editable_columns: Any = None,
    edit_event: Any = "on_table_cell_edit",
    resizable: Any = False,
    reorderable: Any = False,
    reorder_event: Any = "on_table_reorder",
    frozen_left: Any = 0,
    frozen_right: Any = 0,
    column_visibility: Any = False,
    visibility_event: Any = "on_table_visibility",
    density: Any = "comfortable",
    density_toggle: Any = False,
    density_event: Any = "on_table_density",
    responsive_cards: Any = False,
    editable_rows: Any = False,
    edit_row_event: Any = "on_table_row_edit",
    save_row_event: Any = "on_table_row_save",
    cancel_row_event: Any = "on_table_row_cancel",
    editing_rows: Any = None,
    expandable: Any = False,
    expand_event: Any = "on_table_expand",
    expanded_rows: Any = None,
    bulk_actions: Any = None,
    bulk_action_event: Any = "on_table_bulk_action",
    exportable: Any = False,
    export_event: Any = "on_table_export",
    export_formats: Any = None,
    group_by: Any = "",
    group_event: Any = "on_table_group",
    group_toggle_event: Any = "on_table_group_toggle",
    collapsible_groups: Any = True,
    collapsed_groups: Any = None,
    keyboard_nav: Any = False,
    virtual_scroll: Any = False,
    virtual_row_height: Any = 40,
    virtual_buffer: Any = 5,
    server_mode: Any = False,
    facets: Any = False,
    facet_counts: Any = None,
    persist_key: Any = "",
    printable: Any = False,
    column_stats: Any = None,
    footer_aggregations: Any = None,
    row_class_map: Any = None,
    column_groups: Any = None,
    row_drag: Any = False,
    row_drag_event: Any = "on_table_row_drag",
    copyable: Any = False,
    copy_event: Any = "on_table_copy",
    copy_format: Any = "csv",
    importable: Any = False,
    import_event: Any = "on_table_import",
    import_formats: Any = None,
    import_preview: Any = True,
    import_preview_data: Any = None,
    import_errors: Any = None,
    import_pending: Any = False,
    computed_columns: Any = None,
    cell_merge_key: Any = "_merge",
    column_expressions: Any = None,
    expression_event: Any = "on_table_expression",
    active_expressions: Any = None,
    conditional_formatting: Any = None,
    row_click_event: Any = "",
    row_click_value_key: Any = "id",
    row_url: Any = "",
) -> Any:
    """Render a sortable data table with search, filters, selection, pagination, and editing.

    Phase 1 args:
        rows: list of dicts
        columns: list of dicts with keys: key, label, sortable, filterable, filter_type, filter_options, width;
            any other value (a bare name ``"name"``) is the column whose key and label are its text
        sort_by: current sort column key
        sort_desc: sort descending?
        sort_event: djust event for sorting
        page: current page number
        total_pages: total pages
        prev_event: djust event for previous page
        next_event: djust event for next page
        selectable: enable row selection checkboxes
        selected_rows: list of selected row IDs/keys
        select_event: selection event name
        row_key: key field for row identity
        search: show global search box
        search_query: current search value
        search_event: search event name
        search_debounce: debounce ms for search input
        filters: per-column filter values {col_key: value}
        filter_event: filter event name
        loading: show loading/skeleton state
        empty_title: empty state title
        empty_description: empty state description
        empty_icon: empty state icon
        paginate: show pagination controls
        page_event: pagination event name
        striped: alternating row backgrounds
        compact: reduced padding

    Phase 2 args:
        editable_columns: list of column keys that support inline editing
        edit_event: inline cell edit event name
        resizable: enable column resize (client-side JS)
        reorderable: enable column reorder via drag (client-side JS)
        reorder_event: column reorder persist event
        frozen_left: number of columns frozen on the left
        frozen_right: number of columns frozen on the right
        column_visibility: show column visibility dropdown
        visibility_event: column visibility toggle persist event
        density: row density — "compact", "comfortable", or "spacious"
        density_toggle: show density toggle buttons
        density_event: density change event
        responsive_cards: collapse rows to stacked cards on narrow viewports
        editable_rows: enable row edit mode with Edit/Save/Cancel buttons
        edit_row_event: enter row edit mode event
        save_row_event: save edited row event
        cancel_row_event: cancel row edit event
        editing_rows: list of row keys currently in edit mode

    Phase 3 args:
        expandable: enable row expansion with detail rows
        expand_event: row expand toggle event name
        expanded_rows: list of expanded row IDs/keys
        bulk_actions: list of dicts with key/label for bulk action buttons
        bulk_action_event: bulk action event name
        exportable: show export buttons
        export_event: export event name
        export_formats: list of export formats (csv, json)
        group_by: column key to group rows by
        group_event: group change event name
        group_toggle_event: group collapse/expand toggle event
        collapsible_groups: allow group collapse/expand
        collapsed_groups: list of collapsed group values
        keyboard_nav: enable keyboard navigation
        virtual_scroll: enable virtual scrolling for large datasets
        virtual_row_height: row height in px for virtual scroll
        virtual_buffer: number of buffer rows for virtual scroll
        server_mode: explicit server-driven sort/filter/page
        facets: show faceted filtering with counts
        facet_counts: dict of {col_key: {value: count}}
        persist_key: localStorage key for state persistence
        printable: add print-friendly styles
        column_stats: dict of {col_key: {min, max, avg, sum, count}}

    Phase 4 args:
        footer_aggregations: dict of {col_key: "sum"|"avg"|"count"|"min"|"max"}
        row_class_map: dict of {col_key: {value: css_class}} for conditional row styling
        column_groups: list of dicts {label, columns} for multi-level headers
        row_drag: enable row drag-and-drop reorder
        row_drag_event: row reorder event name
        copyable: enable copy rows to clipboard
        copy_event: copy event name
        copy_format: "csv" or "tsv"

    Phase 5 args:
        importable: show import button/dropzone
        import_event: import event name
        import_formats: list of import formats (csv, json)
        import_preview: preview imported data before confirming
        import_preview_data: staged import rows for preview
        import_errors: import validation errors
        import_pending: whether import preview is awaiting confirmation
        computed_columns: list of virtual computed column dicts
        cell_merge_key: row data key holding colspan info
        column_expressions: dict of column expression filter configs
        expression_event: column expression filter event name
        active_expressions: dict of active column expression filters
        conditional_formatting: list of formatting preset dicts

    Phase 6 args (#1110, #1111):
        row_click_event: dj-click event name fired when any <tr> is clicked.
            Empty string (default) disables row-level click events.
            LiveView-idiomatic — preferred over row_url for routing inside
            a LiveView app. CSP-friendly (no inline JS).
        row_click_value_key: row dict key whose value is sent as dj-value-value
            on the dj-click. Default "id". Override for slug-based routing
            (e.g. "uuid", "slug").
        row_url: row dict key holding a URL. When set, the <tr> gets
            data-href, and ``data-table-row-click.js`` (which the table
            loads) navigates to it; no inline handler (#3887). Only an
            http(s) URL or a path starting with ``/`` or ``.`` is followed
            (not ``//host``). row_click_event
            takes precedence when both are set.

    Cell-level link column (#1110):
        column dicts now accept ``link`` (key in row dict holding the
        href) and ``link_class`` (optional CSS class on the <a>). When
        ``col.link`` is set the cell renders as
        ``<a href="{{ row[col.link] }}">{{ row[col.key] }}</a>``;
        otherwise plain text (pre-#1110 behavior).
    """
    # the operands are the signature's parameters, not whatever else is local here (review N3)
    given = locals()
    code = data_table.__code__
    params = {name: given[name] for name in code.co_varnames[: code.co_argcount]}
    from djust.components.rust_handlers import render_data_table

    return render_data_table(**params)


# ---------------------------------------------------------------------------
# 11. Pagination
# ---------------------------------------------------------------------------


def pagination_pages(page: Any, total_pages: Any) -> "list[Any]":
    """The page numbers a pager shows, with ``"..."`` for each gap.

    Shared with the native handler (#3669), so the two engines wire the same buttons.
    """
    # The rule is "the first page, the last, and every page within two of ``page``, with one
    # ``"..."`` per gap". It used to walk every page from 1 to ``total_pages`` to apply it, so a
    # ``total_pages`` read from a request (30 digits) never finished. The pages it keeps are at
    # most five plus the two ends, so they are computed directly. ``range`` is still built (lazily,
    # in constant time) so a ``total_pages`` that is not an int raises the TypeError it raised.
    every = range(1, total_pages + 1)
    if not every:
        return []
    last = every[-1]
    kept = {1, last}
    low, high = 1, 0
    if last > 2:
        # Only a page between the two ends is compared with ``page`` (so a ``page`` that is not a
        # number raises the TypeError it raised, and only when there is such a page).
        try:
            low, high = math.ceil(page - 2), math.floor(page + 2)
        except (ValueError, OverflowError):
            # A ``page`` of NaN or infinity is within two of no page: only the ends are kept.
            low, high = 1, 0
    kept.update(range(max(low, 1), min(high, last) + 1))
    pages: list = []
    for p in sorted(kept):
        if pages and p - pages[-1] > 1:
            pages.append("...")
        pages.append(p)
    return pages


@register.simple_tag
def pagination(
    page: Any = 1,
    total_pages: Any = 1,
    prev_event: Any = "page_prev",
    next_event: Any = "page_next",
) -> str:
    """Render pagination controls."""
    from djust.components.rust_handlers import render_pagination

    return render_pagination(
        page=page, total_pages=total_pages, prev_event=prev_event, next_event=next_event
    )


# ---------------------------------------------------------------------------
# 13. Alert
# ---------------------------------------------------------------------------

_ALERT_ICONS = {
    "info": "&#8505;",
    "success": "&#10003;",
    "warning": "&#9888;",
    "error": "&#10005;",
    "danger": "&#10005;",
}


class AlertNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        alert_type = kw.get("variant", kw.get("type", "info"))
        title = kw.get("title", "")
        dismissible = kw.get("dismissible", False)
        if isinstance(dismissible, str):
            dismissible = dismissible.lower() not in ("false", "0", "")
        event = kw.get("event", "dismiss_alert")

        content = self.nodelist.render(context)

        # Normalise error/danger to the same CSS class
        css_type = "error" if alert_type == "danger" else attr_text(alert_type)
        icon_char = _ALERT_ICONS.get(alert_type, "&#8505;")
        dismissible_cls = " alert-dismissible" if dismissible else ""

        # ARIA: error/warning alerts are assertive ("alert"); info/success
        # are polite ("status"). Both are static role literals.
        aria_role = "alert" if alert_type in ("error", "danger", "warning") else "status"

        title_html = f'<div class="alert-title">{conditional_escape(title)}</div>' if title else ""
        # ``event=None`` (or ``False``, ``""``) is the off state (#4134): no × button.
        # ``component_id=`` names which ``Alert`` it drives.
        close_html = (
            f'<button class="alert-close" aria-label="Dismiss" '
            f'dj-click="{attr_text(event)}"{_cid(kw.get("component_id"))}>&times;</button>'
            if dismissible and not _off(event)
            else ""
        )

        return mark_safe(
            f'<div class="alert alert-{css_type}{dismissible_cls}" role="{aria_role}">'
            f'<span class="alert-icon" aria-hidden="true">{icon_char}</span>'
            f'<div class="alert-body">'
            f"{title_html}"
            f'<div class="alert-message">{content}</div>'
            f"</div>"
            f"{close_html}"
            f"</div>"
        )


@register.tag("alert")
def do_alert(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endalert",))
    parser.delete_first_token()
    return AlertNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 14. Button
# ---------------------------------------------------------------------------


# Variant keyword → CSS class name (#1619). djust-theming's components.css
# ships rules only for .btn-primary / .btn-secondary / .btn-destructive /
# .btn-ghost / .btn-link, so the variant keyword has to map to those
# canonical class names. `danger` is kept as a back-compat alias for
# `destructive` (matching shadcn/Tailwind convention). Variants not in
# this map pass through as `btn-<variant>` with conditional_escape so
# user-defined theme classes still work.
_DJ_BUTTON_VARIANT_CLASS_MAP = {
    "primary": "btn-primary",
    "secondary": "btn-secondary",
    "destructive": "btn-destructive",
    "danger": "btn-destructive",  # deprecated alias, removed no earlier than 3.0.0 (#4207)
    "ghost": "btn-ghost",
    "link": "btn-link",
}


def resolve_dj_button_args(
    label: Any,
    variant: Any,
    event: Any,
    confirm: Any,
    icon: Any,
    disabled: Any,
    loading: Any,
    size: Any,
    preset: Any,
) -> "tuple[Any, Any, Any, Any, Any, bool, bool, Any]":
    """Apply a ``dj_button`` preset and read the boolean flags, exactly as the tag does.

    Shared with the native handler (#3669): which event, confirmation and flags a button
    ends up with must not be decided twice. A preset fills only the arguments the caller left
    at their defaults, so an explicit argument always wins.
    """
    if preset:
        from djust.components.presets import get_preset

        preset_params = get_preset("dj_button", preset)
        if preset_params:
            _defaults = {
                "variant": "primary",
                "event": "",
                "confirm": "",
                "icon": "",
                "disabled": False,
                "loading": False,
                "size": "md",
            }
            if label == "" and "label" in preset_params:
                label = preset_params["label"]
            if variant == _defaults["variant"] and "variant" in preset_params:
                variant = preset_params["variant"]
            if event == _defaults["event"] and "event" in preset_params:
                event = preset_params["event"]
            if confirm == _defaults["confirm"] and "confirm" in preset_params:
                confirm = preset_params["confirm"]
            if icon == _defaults["icon"] and "icon" in preset_params:
                icon = preset_params["icon"]
            if disabled == _defaults["disabled"] and "disabled" in preset_params:
                disabled = preset_params["disabled"]
            if loading == _defaults["loading"] and "loading" in preset_params:
                loading = preset_params["loading"]
            if size == _defaults["size"] and "size" in preset_params:
                size = preset_params["size"]

    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    if isinstance(loading, str):
        loading = loading.lower() not in ("false", "0", "")
    return label, variant, event, confirm, icon, bool(disabled), bool(loading), size


@register.simple_tag
def dj_button(
    label: Any = "",
    variant: Any = "primary",
    event: Any = "",
    confirm: Any = "",
    icon: Any = "",
    disabled: Any = False,
    loading: Any = False,
    size: Any = "md",
    preset: Any = "",
) -> SafeString:
    """Render a button element.

    Args:
        label: button text
        variant: one of ``primary``, ``secondary``, ``destructive``,
            ``ghost``, ``link``. ``danger`` is a deprecated alias for
            ``destructive``, removed no earlier than 3.0.0 (#4207). Any other string is passed
            through verbatim as ``btn-<variant>`` so user-defined theme
            classes still work.
        event: dj-click event name
        confirm: optional JS ``confirm()`` dialog message shown before
            firing the event. Emits the standard ``dj-confirm`` attribute
            consumed by djust's client.js (#1621). Empty string (default)
            emits no attribute and no dialog.
        icon: optional icon HTML/text prepended to label
        disabled: disables the button
        loading: shows spinner and disables button
        size: sm, md, lg (md emits no extra class)
        preset: optional preset name (see ``djust_components.presets``)
    """
    label, variant, event, confirm, icon, disabled, loading, size = resolve_dj_button_args(
        label, variant, event, confirm, icon, disabled, loading, size, preset
    )
    if variant == "danger":
        warn_alias("{% dj_button %}", 'variant="danger"', 'variant="destructive"')

    # Map well-known variants to their canonical CSS class names; for
    # everything else, pass through with conditional_escape (#1619).
    variant_class = _DJ_BUTTON_VARIANT_CLASS_MAP.get(variant, f"btn-{attr_text(variant)}")
    classes = f"btn {variant_class}"
    if size and size != "md":
        classes += f" btn-{attr_text(size)}"
    if loading:
        classes += " btn-loading"

    attrs = f'class="{classes}"'
    if event:
        attrs += f' dj-click="{attr_text(event)}"'
    if confirm:
        # #1621: emit djust's standard dj-confirm attribute so client.js
        # shows a JS confirm() dialog before firing the event. Independent
        # of `event` — client.js handles dj-confirm across multiple
        # directives (dj-click, dj-submit, etc.), so the attr is useful
        # on event-less buttons users have wired up via other directives.
        attrs += f' dj-confirm="{attr_text(confirm)}"'
    if disabled or loading:
        attrs += " disabled"

    spinner_html = '<span class="btn-spinner"></span>' if loading else ""
    icon_html = f'<span class="btn-icon">{conditional_escape(icon)}</span> ' if icon else ""

    return mark_safe(
        f"<button {attrs}>"
        f"{spinner_html}"
        f"{icon_html}"
        f'<span class="btn-label">{conditional_escape(label)}</span>'
        f"</button>"
    )


# ---------------------------------------------------------------------------
# 15. Input field
# ---------------------------------------------------------------------------


@register.simple_tag
def dj_input(
    name: Any = "",
    label: Any = "",
    value: Any = "",
    placeholder: Any = "",
    input_type: Any = "text",
    error: Any = "",
    helper: Any = "",
    required: Any = False,
    disabled: Any = False,
    event: Any = "",
) -> SafeString:
    """Render a labelled text input inside a form-group wrapper."""
    if isinstance(required, str):
        required = required.lower() not in ("false", "0", "")
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_value = attr_text(value)
    e_placeholder = attr_text(placeholder)
    e_type = attr_text(input_type)
    e_error = conditional_escape(error)
    e_helper = conditional_escape(helper)
    dj_event = attr_text(event or name)

    required_attr = " required" if required else ""
    disabled_attr = " disabled" if disabled else ""
    error_cls = " form-input-error" if error else ""
    required_span = '<span class="form-required"> *</span>' if required else ""

    label_html = (
        f'<label class="form-label" for="{e_name}">{e_label}{required_span}</label>'
        if label
        else ""
    )
    error_html = f'<span class="form-error-message">{e_error}</span>' if error else ""
    helper_html = f'<span class="form-helper">{e_helper}</span>' if helper else ""

    return mark_safe(
        f'<div class="form-group">'
        f"{label_html}"
        f'<input class="form-input{error_cls}" type="{e_type}" '
        f'name="{e_name}" id="{e_name}" value="{e_value}" '
        f'placeholder="{e_placeholder}" '
        f'dj-input="{dj_event}"{required_attr}{disabled_attr}>'
        f"{error_html}"
        f"{helper_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 16. Select field
# ---------------------------------------------------------------------------


@register.simple_tag
def dj_select(
    name: Any = "",
    label: Any = "",
    value: Any = "",
    options: Any = None,
    error: Any = "",
    helper: Any = "",
    required: Any = False,
    disabled: Any = False,
    event: Any = "",
) -> SafeString:
    """Render a labelled <select> inside a form-group wrapper.

    Args:
        options: list of dicts {"value":..., "label":...} or list of 2-tuples
    """
    if isinstance(required, str):
        required = required.lower() not in ("false", "0", "")
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    if options is None:
        options = []

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_error = conditional_escape(error)
    e_helper = conditional_escape(helper)
    dj_event = attr_text(event or name)

    required_attr = " required" if required else ""
    disabled_attr = " disabled" if disabled else ""
    error_cls = " form-select-error" if error else ""

    # Normalise options to list of (val, lbl)
    def _opt_pair(opt: Any) -> Any:
        if isinstance(opt, dict):
            return str(opt.get("value", "")), str(opt.get("label", ""))
        if isinstance(opt, (list, tuple)) and len(opt) >= 2:
            return str(opt[0]), str(opt[1])
        return str(opt), str(opt)

    options_html_parts = []
    for opt in options:
        ov, ol = _opt_pair(opt)
        selected_attr = " selected" if str(ov) == str(value) else ""
        options_html_parts.append(
            f'<option value="{attr_text(ov)}"{selected_attr}>{conditional_escape(ol)}</option>'
        )

    required_span = '<span class="form-required"> *</span>' if required else ""
    label_html = (
        f'<label class="form-label" for="{e_name}">{e_label}{required_span}</label>'
        if label
        else ""
    )
    error_html = f'<span class="form-error-message">{e_error}</span>' if error else ""
    helper_html = f'<span class="form-helper">{e_helper}</span>' if helper else ""

    return mark_safe(
        f'<div class="form-group">'
        f"{label_html}"
        f'<select class="form-select{error_cls}" name="{e_name}" id="{e_name}" '
        f'dj-change="{dj_event}"{required_attr}{disabled_attr}>'
        f"{''.join(options_html_parts)}"
        f"</select>"
        f"{error_html}"
        f"{helper_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 17. Checkbox
# ---------------------------------------------------------------------------


@register.simple_tag
def dj_checkbox(
    name: Any = "",
    label: Any = "",
    checked: Any = False,
    value: Any = "on",
    event: Any = "",
    disabled: Any = False,
) -> SafeString:
    """Render a single checkbox input."""
    if isinstance(checked, str):
        checked = checked.lower() not in ("false", "0", "")
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_value = attr_text(value)
    dj_event = attr_text(event or name)

    checked_attr = " checked" if checked else ""
    disabled_attr = " disabled" if disabled else ""

    return mark_safe(
        f'<div class="form-checkbox-wrapper">'
        f'<input class="form-checkbox" type="checkbox" '
        f'name="{e_name}" id="{e_name}" value="{e_value}" '
        f'dj-change="{dj_event}"{checked_attr}{disabled_attr}>'
        f'<label class="form-checkbox-label" for="{e_name}">{e_label}</label>'
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 18. Radio
# ---------------------------------------------------------------------------


@register.simple_tag
def dj_radio(
    name: Any = "",
    label: Any = "",
    value: Any = "",
    current_value: Any = "",
    event: Any = "",
    disabled: Any = False,
    id: Any = "",
) -> SafeString:
    """Render a single radio button.

    ``id`` sets the input's id; by default it is ``<name>_<value>`` with every
    character other than a letter, digit, ``_`` or ``-`` replaced by ``-`` (a
    value with a space made an invalid id). For a group with a legend, render
    the radios inside your own ``<fieldset><legend>``.
    """
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_value = attr_text(value)
    radio_id = attr_text(id or _re.sub(r"[^A-Za-z0-9_-]", "-", f"{name}_{value}"))
    dj_event = attr_text(event or name)

    checked_attr = " checked" if str(value) == str(current_value) else ""
    disabled_attr = " disabled" if disabled else ""

    return mark_safe(
        f'<div class="form-radio-wrapper">'
        f'<input class="form-radio" type="radio" '
        f'name="{e_name}" id="{radio_id}" value="{e_value}" '
        f'dj-change="{dj_event}"{checked_attr}{disabled_attr}>'
        f'<label class="form-radio-label" for="{radio_id}">{e_label}</label>'
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 19. Textarea
# ---------------------------------------------------------------------------


@register.simple_tag
def dj_textarea(
    name: Any = "",
    label: Any = "",
    value: Any = "",
    placeholder: Any = "",
    rows: Any = 4,
    error: Any = "",
    helper: Any = "",
    required: Any = False,
    disabled: Any = False,
    event: Any = "",
) -> SafeString:
    """Render a labelled <textarea> inside a form-group wrapper."""
    if isinstance(required, str):
        required = required.lower() not in ("false", "0", "")
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")
    try:
        rows = int(rows)
    except (ValueError, TypeError):
        rows = 4

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_value = conditional_escape(value)
    e_placeholder = attr_text(placeholder)
    e_error = conditional_escape(error)
    e_helper = conditional_escape(helper)
    dj_event = attr_text(event or name)

    required_attr = " required" if required else ""
    disabled_attr = " disabled" if disabled else ""
    error_cls = " form-input-error" if error else ""
    required_span = '<span class="form-required"> *</span>' if required else ""

    label_html = (
        f'<label class="form-label" for="{e_name}">{e_label}{required_span}</label>'
        if label
        else ""
    )
    error_html = f'<span class="form-error-message">{e_error}</span>' if error else ""
    helper_html = f'<span class="form-helper">{e_helper}</span>' if helper else ""

    return mark_safe(
        f'<div class="form-group">'
        f"{label_html}"
        f'<textarea class="form-input{error_cls}" name="{e_name}" id="{e_name}" '
        f'rows="{rows}" placeholder="{e_placeholder}" '
        f'dj-input="{dj_event}"{required_attr}{disabled_attr}>'
        f"{e_value}</textarea>"
        f"{error_html}"
        f"{helper_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 19b. Radio group (#3961)
# ---------------------------------------------------------------------------


def _radio_group_options(options: Any, field: Any) -> list[tuple[Any, Any, bool]]:
    """``(value, label, disabled)`` per option of a radio group.

    ``options`` is a list of dicts (``value``, ``label``, optional ``disabled``), of
    ``(value, label)`` pairs or of plain values. With ``field=`` and no ``options``, a Django
    choice field's own choices (optgroups flattened).
    """
    if options is None and field is not None:
        choices = getattr(getattr(field, "field", None), "choices", None) or []
        options = []
        for choice_value, choice_label in choices:
            if isinstance(choice_label, (list, tuple)):  # an optgroup
                options.extend({"value": v, "label": lb} for v, lb in choice_label)
            else:
                options.append({"value": choice_value, "label": choice_label})
    out: list[tuple[Any, Any, bool]] = []
    for opt in options or []:
        if isinstance(opt, dict):
            out.append(
                (opt.get("value", ""), opt.get("label", ""), _truthy_flag(opt.get("disabled")))
            )
        elif isinstance(opt, (list, tuple)) and len(opt) == 2:
            out.append((opt[0], opt[1], False))
        else:
            out.append((opt, opt, False))
    return out


@register.simple_tag
def dj_radio_group(
    name: Any = "",
    label: Any = "",
    options: Any = None,
    value: Any = "",
    event: Any = "",
    error: Any = "",
    helper: Any = "",
    required: Any = False,
    disabled: Any = False,
    describedby: Any = "",
    invalid: Any = False,
    field: Any = None,
    id: Any = "",
) -> SafeString:
    """Render a group of radio buttons that assistive technology reads as one control.

    A lone ``{% dj_radio %}`` is announced with no group name, no required state and no
    description. This renders the group: a ``<fieldset role="radiogroup">`` named by its
    ``<legend>``, one ``<input type="radio">`` with its own ``<label for>`` per option (ids
    ``<group id>_<index>``, never the option value), and the help text and error as the group's
    ``aria-describedby`` (an error also sets ``aria-invalid``).

    Args:
        name: the radios' shared ``name``
        label: the group's name, rendered as the ``<legend>``
        options: list of dicts ``{"value", "label", "disabled"}``, of ``(value, label)`` pairs, or
            of plain values
        value: the checked option's value
        event: ``dj-change`` event for every radio (default: ``name``)
        error / helper: text that describes the group
        required: ``aria-required`` on the group and ``required`` on each radio
        disabled: disables every radio
        describedby: extra element ids for the group's ``aria-describedby``
        invalid: sets ``aria-invalid`` (an ``error`` does too)
        field: a Django BoundField; fills name, label, value, options (its choices), error, help
            text and required, and its ``auto_id`` becomes the group's id
        id: the group's id (default: ``name``); the legend, help and error ids derive from it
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
    required = _truthy_flag(required)
    disabled = _truthy_flag(disabled)

    # One id scheme, every character a valid id: a value or a name with a space or a bracket
    # made an invalid id (and a ``<label for>`` that pointed nowhere).
    group_id = attr_text(_re.sub(r"[^A-Za-z0-9_-]", "-", str(id or name or "radio-group")))
    legend_id = f"{group_id}-legend"
    e_name = attr_text(name)
    e_event = attr_text(event or name)
    e_error = conditional_escape(error)
    e_helper = conditional_escape(helper)

    group_attrs = f' id="{group_id}" class="dj-radio-group" role="radiogroup"'
    if label:
        group_attrs += f' aria-labelledby="{legend_id}"'
    if required:
        group_attrs += ' aria-required="true"'
    group_attrs += field_aria_attrs(str(group_id), error, helper, describedby, invalid)

    required_span = '<span class="form-required" aria-hidden="true"> *</span>' if required else ""
    legend_html = (
        f'<legend id="{legend_id}" class="dj-radio-group__legend form-label">'
        f"{conditional_escape(label)}{required_span}</legend>"
        if label
        else ""
    )

    required_attr = " required" if required else ""
    options_html = ""
    for index, (raw_value, option_label, option_disabled) in enumerate(
        _radio_group_options(options, field)
    ):
        option_id = f"{group_id}_{index}"
        # The RAW text decides "checked" (#3927); escaping is for output only.
        checked_attr = " checked" if _exact_str(raw_value) == _exact_str(value) else ""
        disabled_attr = " disabled" if disabled or option_disabled else ""
        options_html += (
            f'<div class="form-radio-wrapper dj-radio-option">'
            f'<input class="form-radio" type="radio" name="{e_name}" id="{option_id}" '
            f'value="{attr_text(raw_value)}" dj-change="{e_event}"'
            f"{checked_attr}{disabled_attr}{required_attr}>"
            f'<label class="form-radio-label" for="{option_id}">'
            f"{conditional_escape(option_label)}</label>"
            f"</div>"
        )

    helper_html = (
        f'<span class="form-helper" id="{group_id}-helper">{e_helper}</span>' if helper else ""
    )
    error_html = (
        f'<span class="form-error-message" id="{group_id}-error">{e_error}</span>' if error else ""
    )
    return mark_safe(
        f"<fieldset{group_attrs}>{legend_html}{options_html}{helper_html}{error_html}</fieldset>"
    )


# ---------------------------------------------------------------------------
# 20. Form Group (block tag)
# ---------------------------------------------------------------------------


class FormGroupNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        label = kw.get("label", "")
        error = kw.get("error", "")
        helper = kw.get("helper", "")
        required = kw.get("required", False)
        if isinstance(required, str):
            required = required.lower() not in ("false", "0", "")
        for_input = kw.get("for_input", "")

        content = self.nodelist.render(context)

        for_attr = f' for="{attr_text(for_input)}"' if for_input else ""
        required_html = '<span class="form-required"> *</span>' if required else ""
        label_html = (
            f'<label class="form-label"{for_attr}>{conditional_escape(label)}{required_html}</label>'
            if label
            else ""
        )
        error_html = (
            f'<span class="form-error-message">{conditional_escape(error)}</span>' if error else ""
        )
        helper_html = (
            f'<span class="form-helper">{conditional_escape(helper)}</span>' if helper else ""
        )

        return mark_safe(
            f'<div class="form-group">{label_html}{content}{error_html}{helper_html}</div>'
        )


@register.tag("form_group")
def do_form_group(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endform_group",))
    parser.delete_first_token()
    return FormGroupNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 21. Spinner
# ---------------------------------------------------------------------------


@register.simple_tag
def spinner(size: Any = "md", color: Any = "primary") -> SafeString:
    """Render an animated spinner."""
    e_size = attr_text(size)
    e_color = attr_text(color)
    return mark_safe(
        f'<span class="spinner spinner-{e_size} spinner-{e_color}" '
        f'aria-label="Loading" role="status"></span>'
    )


# ---------------------------------------------------------------------------
# 22. Skeleton
# ---------------------------------------------------------------------------


@register.simple_tag
def skeleton(skeleton_type: Any = "text", lines: Any = 3) -> SafeString:
    """Render skeleton loading placeholder.

    Args:
        skeleton_type: text, card, avatar, table
        lines: number of lines for text/table type
    """
    try:
        lines = int(lines)
    except (ValueError, TypeError):
        lines = 3

    if skeleton_type == "avatar":
        return mark_safe('<div class="skeleton-avatar"></div>')

    if skeleton_type == "card":
        inner_lines = "".join('<div class="skeleton-line"></div>' for _ in range(max(1, lines)))
        return mark_safe(
            f'<div class="skeleton-card">'
            f'<div class="skeleton-card-header"></div>'
            f'<div class="skeleton-card-body">{inner_lines}</div>'
            f"</div>"
        )

    if skeleton_type == "table":
        rows = "".join('<div class="skeleton-line"></div>' for _ in range(max(1, lines)))
        return mark_safe(
            f'<div class="skeleton-table">'
            f'<div class="skeleton-line skeleton-line-header"></div>'
            f"{rows}"
            f"</div>"
        )

    # Default: text lines
    line_html = "".join('<div class="skeleton-line"></div>' for _ in range(max(1, lines)))
    return mark_safe(f'<div class="skeleton-text">{line_html}</div>')


# ---------------------------------------------------------------------------
# 23. Breadcrumb
# ---------------------------------------------------------------------------


@register.simple_tag
def breadcrumb(items: Any = None) -> SafeString:
    """Render breadcrumb navigation.

    Args:
        items: list of dicts {"label":..., "url":..., "active": False}
    """
    if not items:
        return mark_safe('<nav class="breadcrumb"></nav>')

    parts = []
    for i, item in enumerate(items):
        if isinstance(item, dict):
            lbl = item.get("label", "")
            url = item.get("url", "")
            active = item.get("active", False)
        else:
            lbl, url, active = str(item), "", False

        e_lbl = conditional_escape(lbl)
        e_url = safe_url(url)

        if active or not url:
            crumb = f'<span class="breadcrumb-item breadcrumb-active">{e_lbl}</span>'
        else:
            crumb = f'<a class="breadcrumb-item breadcrumb-link" href="{e_url}">{e_lbl}</a>'

        parts.append(crumb)
        if i < len(items) - 1:
            parts.append('<span class="breadcrumb-separator">&#8250;</span>')

    return mark_safe(f'<nav class="breadcrumb">{"".join(parts)}</nav>')


# ---------------------------------------------------------------------------
# 24. Empty State
# ---------------------------------------------------------------------------


@register.simple_tag
def empty_state(
    title: Any = "",
    description: Any = "",
    icon: Any = "",
    action_label: Any = "",
    action_event: Any = "",
) -> SafeString:
    """Render an empty-state placeholder with optional CTA."""
    e_title = conditional_escape(title)
    e_description = conditional_escape(description)
    e_icon = conditional_escape(icon)
    e_action_label = conditional_escape(action_label)
    e_action_event = attr_text(action_event)

    icon_html = f'<div class="empty-state-icon">{e_icon}</div>' if icon else ""
    title_html = f'<h3 class="empty-state-title">{e_title}</h3>' if title else ""
    desc_html = f'<p class="empty-state-description">{e_description}</p>' if description else ""
    action_html = ""
    if action_label:
        action_html = (
            f'<button class="btn btn-primary empty-state-action" '
            f'dj-click="{e_action_event}">{e_action_label}</button>'
        )

    return mark_safe(
        f'<div class="empty-state">{icon_html}{title_html}{desc_html}{action_html}</div>'
    )


# ---------------------------------------------------------------------------
# 25. Divider
# ---------------------------------------------------------------------------


@register.simple_tag
def dj_divider(label: Any = "", vertical: Any = False) -> SafeString:
    """Render a horizontal or vertical divider, optionally with a label."""
    if isinstance(vertical, str):
        vertical = vertical.lower() not in ("false", "0", "")

    orientation_cls = "divider-vertical" if vertical else "divider-horizontal"

    if label:
        e_label = conditional_escape(label)
        return mark_safe(f'<div class="divider-label"><span>{e_label}</span></div>')

    return mark_safe(f'<hr class="divider {orientation_cls}">')


# ---------------------------------------------------------------------------
# 26. Switch / Toggle
# ---------------------------------------------------------------------------


@register.simple_tag
def switch(
    name: Any = "",
    checked: Any = False,
    label: Any = "",
    event: Any = "toggle",
    size: Any = "md",
    disabled: Any = False,
) -> SafeString:
    """Render an accessible switch/toggle."""
    if isinstance(checked, str):
        checked = checked.lower() not in ("false", "0", "")
    if isinstance(disabled, str):
        disabled = disabled.lower() not in ("false", "0", "")

    e_name = attr_text(name)
    e_label = conditional_escape(label)
    e_event = attr_text(event)
    e_size = attr_text(size)

    checked_attr = " checked" if checked else ""
    disabled_attr = " disabled" if disabled else ""
    switch_id = e_name

    label_html = f'<span class="switch-label">{e_label}</span>' if label else ""

    return mark_safe(
        f'<label class="switch-wrapper switch-{e_size}">'
        f'<span class="switch">'
        f'<input type="checkbox" name="{e_name}" id="{switch_id}" '
        f'class="switch-input" dj-change="{e_event}"{checked_attr}{disabled_attr}>'
        f'<span class="switch-track"></span>'
        f'<span class="switch-thumb"></span>'
        f"</span>"
        f"{label_html}"
        f"</label>"
    )


# ---------------------------------------------------------------------------
# 27. Stat Card
# ---------------------------------------------------------------------------


@register.simple_tag
def stat_card(
    label: Any = "",
    value: Any = "",
    trend: Any = "",
    description: Any = "",
    trend_direction: Any = "",
) -> SafeString:
    """Render a metric/stat card."""
    e_label = conditional_escape(label)
    e_value = conditional_escape(value)
    e_trend = conditional_escape(trend)
    e_description = conditional_escape(description)
    e_dir = attr_text(trend_direction)

    trend_html = ""
    if trend:
        dir_cls = f" trend-{e_dir}" if trend_direction else ""
        arrow = {"up": "&#8593;", "down": "&#8595;", "flat": "&#8212;"}.get(trend_direction, "")
        trend_html = f'<span class="stat-trend{dir_cls}">{arrow} {e_trend}</span>'

    desc_html = f'<p class="stat-description">{e_description}</p>' if description else ""

    return mark_safe(
        f'<div class="stat-card">'
        f'<div class="stat-label">{e_label}</div>'
        f'<div class="stat-value">{e_value}</div>'
        f"{trend_html}"
        f"{desc_html}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# 28. Tag / Chip
# ---------------------------------------------------------------------------


@register.simple_tag
def dj_tag(
    label: Any = "",
    variant: Any = "default",
    dismissible: Any = False,
    event: Any = "dismiss_tag",
    size: Any = "",
) -> SafeString:
    """Render a tag/chip element."""
    if isinstance(dismissible, str):
        dismissible = dismissible.lower() not in ("false", "0", "")

    e_label = conditional_escape(label)
    e_variant = attr_text(variant)
    e_event = attr_text(event)
    size_cls = f" tag-{attr_text(size)}" if size else ""

    close_html = (
        f'<button class="tag-close" dj-click="{e_event}">&times;</button>' if dismissible else ""
    )

    return mark_safe(f'<span class="tag tag-{e_variant}{size_cls}">{e_label}{close_html}</span>')


# ---------------------------------------------------------------------------
# 29. Timeline (block tag)
# ---------------------------------------------------------------------------


class TimelineNode(template.Node):
    def __init__(self, nodelist: Any) -> None:
        self.nodelist = nodelist

    def render(self, context: Any) -> SafeString:
        content = self.nodelist.render(context)
        return mark_safe(f'<div class="timeline">{content}</div>')


@register.tag("timeline")
def do_timeline(parser: Any, token: Any) -> template.Node:
    nodelist = parser.parse(("endtimeline",))
    parser.delete_first_token()
    return TimelineNode(nodelist)


# ---------------------------------------------------------------------------
# 30. Timeline Item (block tag)
# ---------------------------------------------------------------------------


class TimelineItemNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        title = kw.get("title", "")
        time = kw.get("time", "")

        content = self.nodelist.render(context)

        title_html = (
            f'<div class="timeline-title">{conditional_escape(title)}</div>' if title else ""
        )
        time_html = f'<div class="timeline-time">{conditional_escape(time)}</div>' if time else ""

        return mark_safe(
            f'<div class="timeline-item">'
            f'<div class="timeline-marker"></div>'
            f'<div class="timeline-content">'
            f"{title_html}"
            f"{time_html}"
            f"{content}"
            f"</div>"
            f"</div>"
        )


@register.tag("timeline_item")
def do_timeline_item(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endtimeline_item",))
    parser.delete_first_token()
    return TimelineItemNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# 31. Stepper
# ---------------------------------------------------------------------------


#: What a screen reader adds to a completed step that is not the current one. The state used to be a
#: CSS class only, so it reached nobody who could not see the colour (WCAG 1.3.1, 1.4.1).
_STEP_COMPLETED = mark_safe('<span class="sr-only"> (completed)</span>')
_STEP_CURRENT = mark_safe(' aria-current="step"')


def render_stepper(
    entries: Any,
    active: int,
    event: Any,
    *,
    number_class: str,
    label_class: str,
    component_id: Any = "",
) -> SafeString:
    """The markup of ``{% stepper %}``, shared by the Django tag and the Rust handler (#3970).

    An ordered list, one ``<li>`` per step. A step is a real ``<button type="button">``, so it
    takes focus, Enter and Space activate it, and it never submits a form it sits in; the
    current step carries ``aria-current="step"`` and a completed one says so in text.

    ``entries`` is ``(label, li_class, completed)`` per step. The caller decides which classes a
    step wears (the two engines differ on when a step counts as complete, which is the
    template-library parity issue, #3663); the structure is decided here, once. ``event`` is
    escaped for an attribute, whatever it is marked as (#3898). ``component_id`` names the
    ``Stepper`` the steps drive (#4134).
    """
    cid = mark_safe(_cid(component_id))
    items = format_html_join(
        "",
        '<li class="{}"><button type="button" class="stepper-step-button"{} '
        'dj-click="{}" dj-value-value="{}"{}><span class="{}">{}</span> <span class="{}">{}</span>{}'
        "</button></li>",
        (
            (
                li_class,
                _STEP_CURRENT if i == active else "",
                attr_text(event),
                i,
                cid,
                number_class,
                i + 1,
                label_class,
                label,
                _STEP_COMPLETED if completed and i != active else "",
            )
            for i, (label, li_class, completed) in enumerate(entries)
        ),
    )
    return format_html('<ol class="stepper">{}</ol>', items)


@register.simple_tag
def stepper(
    steps: Any = None, active: Any = 0, event: Any = "set_step", component_id: Any = ""
) -> SafeString:
    """Render a step indicator.

    The steps are an ordered list of buttons; the current one is
    ``aria-current="step"`` and a completed one is announced as such.

    Args:
        steps: list of dicts {"label":..., "complete": False} or list of strings
        active: 0-based index of the current step
        event: dj-click event name for step navigation
        component_id: the ``Stepper`` the steps drive, when a view declares two (#4134)
    """
    if not steps:
        return render_stepper([], 0, event, number_class="", label_class="")

    try:
        active = int(active)
    except (ValueError, TypeError):
        active = 0

    entries = []
    for i, step in enumerate(steps):
        if isinstance(step, dict):
            lbl = step.get("label", "")
            complete = bool(step.get("complete", False))
        else:
            lbl = str(step)
            complete = False

        cls = "stepper-step"
        if i == active:
            cls += " stepper-step-active"
        if complete:
            cls += " stepper-step-complete"
        entries.append((lbl, cls, complete))

    return render_stepper(
        entries,
        active,
        event,
        number_class="stepper-number",
        label_class="stepper-label",
        component_id=component_id,
    )


# ===========================================================================
# TIER 2 REMAINING + TIER 3 COMPONENTS
# ===========================================================================

# ---------------------------------------------------------------------------
# 32. Code Block
# ---------------------------------------------------------------------------


@register.simple_tag
def code_block(
    code: Any = "",
    language: Any = "",
    filename: Any = "",
    copy_event: Any = "copy_code",
    highlight: Any = True,
    theme: Any = "github-dark",
) -> SafeString:
    """Render a syntax-highlighted code block with optional copy button.

    Args:
        highlight: When True (default), loads djust's vendored highlight.js
            (declared in djust_assets.json).
        theme: highlight.js theme name (default "github-dark").
    """
    if isinstance(highlight, str):
        highlight = highlight.lower() not in ("false", "0", "")

    e_language = conditional_escape(language or "text")
    a_language = attr_text(language or "text")
    e_filename = conditional_escape(filename)
    e_code = conditional_escape(code)
    # Theme is interpolated inside a <script> — HTML escaping is insufficient.
    # Restrict to alphanumeric, hyphens, and underscores to prevent injection.
    safe_theme = theme if _re.match(r"^[a-zA-Z0-9_-]+$", str(theme)) else "github-dark"
    e_theme = attr_text(safe_theme)

    filename_html = f'<span class="code-block-filename">{e_filename}</span>' if filename else ""
    lang_html = f'<span class="code-block-lang">{e_language}</span>'
    # Copying is the client bundle's delegated ``.code-block-copy`` behaviour
    # (no inline handler, so a strict CSP does not block it).
    copy_html = '<button type="button" class="code-block-copy">Copy</button>'

    highlight_html = ""
    loader = ""
    if highlight:
        import json

        from django.templatetags.static import static

        from djust.assets.tags import asset_source, asset_tags

        # Only the theme stylesheet is a tag: raises ImproperlyConfigured
        # naming the vendored themes for an unknown one.
        loader = str(asset_tags("highlight.js", str(theme), file_type="style"))
        # The library is injected ONCE per page by code-block-highlight.js
        # (guarded by __djcHljsLoading) instead of a <script src> per block,
        # which made 30 blocks parse and execute it 30 times. That small
        # static script (not an inline one, which a strict CSP refuses) runs
        # after each block and reads the library's URL, integrity and
        # crossorigin from its data-hljs attribute. They come from
        # djust.assets (settings and the vendored file, never user input).
        src, integrity, cross_origin = asset_source("highlight.js", file_type="script")
        hljs_json = json.dumps(
            {
                "src": src,
                "integrity": integrity,
                "crossOrigin": "anonymous" if cross_origin else None,
            }
        )
        highlight_html = (
            f'<script src="{attr_text(static("djust_components/code-block-highlight.js"))}" '
            f'data-hljs="{attr_text(hljs_json)}" defer></script>'
        )

    # `loader` is format_html output from asset_tags (djust.assets.tags), so
    # it is already-escaped, safe markup: embedding it verbatim is fine. It
    # sits before <pre> so the highlighter script's previousElementSibling is
    # still the <pre>.
    return mark_safe(
        f'<div class="code-block" data-highlight="{e_theme if highlight else ""}">'
        f'<div class="code-block-header">'
        f"{filename_html}{lang_html}{copy_html}"
        f"</div>"
        f'{loader}<pre class="code-block-pre"><code class="language-{a_language}">{e_code}</code></pre>'
        f"{highlight_html}"
        f"</div>"
    )
