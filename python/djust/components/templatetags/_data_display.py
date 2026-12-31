"""Part of ``djust.components.templatetags.djust_components``."""

from __future__ import annotations

from typing import Any
from django.utils.safestring import SafeString
from djust.components.utils import component_id_attr as _cid
import json as _json
from djust.components.templatetags._registry import _parse_kv_args
from djust.components.templatetags._registry import _resolve
from djust.components.utils import attr_text
from djust._internal.render.template_guards import call_method_for_template
from django.utils.html import conditional_escape
from djust.components.utils import data_url_attr
from django.utils.html import escape
from django.utils.safestring import mark_safe
from djust.components.templatetags._registry import register
from djust.components.utils import safe_url
from djust.components.utils import style_attrs
from django import template
from djust.components.templatetags._core_helpers import _item_attr, _plain_kwargs


# ---------------------------------------------------------------------------
# Filter Bar (#166)
# ---------------------------------------------------------------------------


#: The context key a ``{% filter_bar %}`` sets for the controls rendered in its body (#3878).
_FILTER_FRAME = "_djust_filter_frame"
#: What a control leaves in its bar's rendered body; the bar removes it.
_FILTER_SLOT = "<!--djust-filter-slot-->"


class _FilterControlNode(template.Node):
    """A ``{% filter_* %}`` control: it hands its resolved arguments to the nearest enclosing
    ``{% filter_bar %}``, which draws it (#3878). Like the native child, it is found wherever
    the bar's body renders it, inside ``{% if %}`` / ``{% for %}`` too. Outside a bar it
    draws nothing."""

    KIND = ""

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        controls = context.get(_FILTER_FRAME)
        if not isinstance(controls, list):
            return SafeString("")
        controls.append((self.KIND, _plain_kwargs(self.kwargs, context)))
        return SafeString(_FILTER_SLOT)


class FilterSelectNode(_FilterControlNode):
    KIND = "select"


class FilterDateRangeNode(_FilterControlNode):
    KIND = "date_range"


class FilterSearchNode(_FilterControlNode):
    KIND = "search"


def render_filter_bar(
    kw: Any, controls: Any, *, default_id: Any = None, extra_html: Any = ""
) -> SafeString:
    """Markup for ``{% filter_bar %}``, shared by the Django tag and the native handler (#3669).

    ``kw`` is the bar's own resolved arguments; ``controls`` is a list of ``(kind, kwargs)``
    with ``kind`` one of ``select`` / ``date_range`` / ``search`` and ``kwargs`` the child
    tag's resolved arguments. The bar owns ``event`` and ``clear_event``: a child's own
    ``event=`` is never read. ``default_id`` is the id used when the bar has none: the constant
    ``filter-bar`` on both engines (#4331; the Django tag used to draw a random one, which a socket
    re-render changed on every patch). ``extra_html`` is appended inside the controls row (the native handler keeps
    whatever else the template put in the bar; the Django tag has none).
    """
    bar_id = kw.get("id", default_id if default_id is not None else "filter-bar")
    event = kw.get("event", "filter_change")
    custom_class = kw.get("class", "")
    clear_event = kw.get("clear_event", "filter_clear")

    cls = "dj-filter-bar"
    if custom_class:
        cls += f" {attr_text(custom_class)}"

    e_event = attr_text(event)
    e_clear = attr_text(clear_event)

    parts = []
    has_values = False
    for kind, nkw in controls:
        if kind == "select":
            raw_name = nkw.get("name", "")
            name = attr_text(raw_name)
            label = conditional_escape(nkw.get("label", raw_name))
            options = nkw.get("options", [])
            value = nkw.get("value", "")
            if value:
                has_values = True
            opt_html = f'<option value="">{label}</option>'
            if isinstance(options, list):
                for opt in options:
                    if isinstance(opt, dict):
                        ov = conditional_escape(str(opt.get("value", "")))
                        ol = conditional_escape(str(opt.get("label", ov)))
                        av = attr_text(opt.get("value", ""))  # the value= attribute (#3904)
                    else:
                        ov = conditional_escape(str(opt))
                        ol = ov
                        av = attr_text(opt)
                    selected = (
                        " selected"
                        if str(opt.get("value", opt) if isinstance(opt, dict) else opt)
                        == str(value)
                        else ""
                    )
                    opt_html += f'<option value="{av}"{selected}>{ol}</option>'
            parts.append(
                f'<div class="dj-filter-bar__control dj-filter-bar__select-wrap">'
                f'<select class="dj-filter-bar__select" name="{name}" '
                f'dj-change="{e_event}">{opt_html}</select></div>'
            )
        elif kind == "date_range":
            raw_name = nkw.get("name", "")
            name = attr_text(raw_name)
            label = conditional_escape(nkw.get("label", raw_name))
            value_start = attr_text(str(nkw.get("start", "")))
            value_end = attr_text(str(nkw.get("end", "")))
            if value_start or value_end:
                has_values = True
            parts.append(
                f'<div class="dj-filter-bar__control dj-filter-bar__date-range">'
                f'<label class="dj-filter-bar__label">{label}</label>'
                f'<input class="dj-filter-bar__date" type="date" name="{name}_start" '
                f'value="{value_start}" dj-change="{e_event}">'
                f'<span class="dj-filter-bar__date-sep">&ndash;</span>'
                f'<input class="dj-filter-bar__date" type="date" name="{name}_end" '
                f'value="{value_end}" dj-change="{e_event}"></div>'
            )
        elif kind == "search":
            name = attr_text(nkw.get("name", ""))
            placeholder = attr_text(nkw.get("placeholder", "Search\u2026"))
            value = attr_text(str(nkw.get("value", "")))
            debounce = nkw.get("debounce", 300)
            if value:
                has_values = True
            parts.append(
                f'<div class="dj-filter-bar__control dj-filter-bar__search-wrap">'
                f'<input class="dj-filter-bar__search" type="search" name="{name}" '
                f'placeholder="{placeholder}" value="{value}" '
                f'dj-input="{e_event}" dj-debounce="{int(debounce)}"></div>'
            )

    clear_html = ""
    if has_values:
        clear_html = (
            f'<div class="dj-filter-bar__actions">'
            f'<button class="dj-filter-bar__clear" dj-click="{e_clear}">Clear filters</button></div>'
        )

    return mark_safe(
        f'<div class="{cls}" id="{attr_text(bar_id)}" role="search">'
        f'<div class="dj-filter-bar__controls">{"".join(parts)}{extra_html}</div>'
        f"{clear_html}</div>"
    )


class FilterBarNode(template.Node):
    """Renders its body, as the native handler is handed it (#3878): the controls the body
    rendered, at any depth, are the bar's; a bar inside the bar and any other content are kept
    after them, as the native bar keeps them."""

    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = _plain_kwargs(self.kwargs, context)
        controls: list[tuple[str, dict[str, Any]]] = []
        with context.push(**{_FILTER_FRAME: controls}):
            body = str(self.nodelist.render(context))
        rest = body.replace(_FILTER_SLOT, "")
        return render_filter_bar(kw, controls, extra_html=mark_safe(rest) if rest.strip() else "")


@register.tag("filter_bar")
def do_filter_bar(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endfilter_bar",))
    parser.delete_first_token()
    return FilterBarNode(nodelist, kwargs)


@register.tag("filter_select")
def do_filter_select(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return FilterSelectNode(kwargs)


@register.tag("filter_date_range")
def do_filter_date_range(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return FilterDateRangeNode(kwargs)


@register.tag("filter_search")
def do_filter_search(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return FilterSearchNode(kwargs)


# ---------------------------------------------------------------------------
# Avatar Group
# ---------------------------------------------------------------------------


class AvatarGroupNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        users = kw.get("users", [])
        max_display = int(kw.get("max", 5))
        size = kw.get("size", "md")
        custom_class = kw.get("class", "")

        e_size = attr_text(str(size))
        e_class = attr_text(str(custom_class))

        visible = users[:max_display]
        overflow = len(users) - max_display

        avatars_html = []
        for i, user in enumerate(visible):
            if isinstance(user, dict):
                name = user.get("name", "")
                src = user.get("avatar", "") or user.get("src", "")
            elif hasattr(user, "get_full_name"):
                name = call_method_for_template(user, "get_full_name") or str(user)
                src = getattr(user, "avatar", "")
                if hasattr(src, "url"):
                    src = src.url
            else:
                name = str(user)
                src = ""
            e_name = attr_text(name)  # only in title= / alt=
            e_src = data_url_attr(src, image=True)
            initials = conditional_escape("".join(w[0].upper() for w in str(name).split()[:2] if w))
            z = len(visible) - i
            if e_src:
                avatars_html.append(
                    f'<span class="dj-avatar-group__item" title="{e_name}"{style_attrs(z_index=z)}>'
                    f'<img src="{e_src}" alt="{e_name}" class="dj-avatar-group__img">'
                    f"</span>"
                )
            else:
                avatars_html.append(
                    f'<span class="dj-avatar-group__item dj-avatar-group__initials" '
                    f'title="{e_name}"{style_attrs(z_index=z)}>{initials}</span>'
                )

        overflow_html = ""
        if overflow > 0:
            overflow_html = (
                f'<span class="dj-avatar-group__item dj-avatar-group__overflow">+{overflow}</span>'
            )

        cls = f"dj-avatar-group dj-avatar-group--{e_size}"
        if e_class:
            cls += f" {e_class}"
        return mark_safe(f'<div class="{cls}">{"".join(avatars_html)}{overflow_html}</div>')


@register.tag("avatar_group")
def do_avatar_group(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return AvatarGroupNode(kwargs)


# ---------------------------------------------------------------------------
# Hover Card
# ---------------------------------------------------------------------------


class HoverCardNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        trigger = kw.get("trigger", "")
        position = kw.get("position", "bottom")
        delay_in = kw.get("delay_in", 200)
        delay_out = kw.get("delay_out", 300)
        custom_class = kw.get("class", "")

        e_trigger = conditional_escape(str(trigger))
        e_position = attr_text(str(position))
        e_class = attr_text(str(custom_class))

        content = self.nodelist.render(context)

        cls = f"dj-hover-card dj-hover-card--{e_position}"
        if e_class:
            cls += f" {e_class}"
        return mark_safe(
            f'<span class="{cls}" data-delay-in="{int(delay_in)}" '
            f'data-delay-out="{int(delay_out)}">'
            f'<span class="dj-hover-card__trigger" tabindex="0">{e_trigger}</span>'
            f'<div class="dj-hover-card__content">{content}</div>'
            f"</span>"
        )


@register.tag("hover_card")
def do_hover_card(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endhover_card",))
    parser.delete_first_token()
    return HoverCardNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Notification Popover
# ---------------------------------------------------------------------------


class NotificationPopoverNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        notifications = kw.get("notifications", [])
        unread_count = int(kw.get("unread_count", 0))
        mark_read_event = kw.get("mark_read_event", "mark_read")
        toggle_event = kw.get("toggle_event", "toggle_notifications")
        is_open = kw.get("open", False)
        custom_class = kw.get("class", "")
        title = kw.get("title", "Notifications")

        e_mark_read = attr_text(str(mark_read_event))
        e_toggle = attr_text(str(toggle_event))
        e_class = attr_text(str(custom_class))
        e_title = conditional_escape(str(title))

        badge_html = ""
        if unread_count > 0:
            display = "99+" if unread_count > 99 else str(unread_count)
            badge_html = f'<span class="dj-notif-popover__badge">{display}</span>'

        open_attr = " data-open" if is_open else ""
        cls = "dj-notif-popover"
        if e_class:
            cls += f" {e_class}"

        # ``component_id=`` names which ``NotificationCenter`` the bell drives (#4134).
        bell_html = (
            f'<button class="dj-notif-popover__bell" dj-click="{e_toggle}"'
            f"{_cid(kw.get('component_id'))} "
            f'aria-label="Notifications">'
            f'<svg class="dj-notif-popover__icon" viewBox="0 0 24 24" fill="none" '
            f'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round" width="20" height="20">'
            f'<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/>'
            f'<path d="M13.73 21a2 2 0 0 1-3.46 0"/>'
            f"</svg>"
            f"{badge_html}"
            f"</button>"
        )

        items_html = []
        for notif in notifications:
            if isinstance(notif, dict):
                n_id = notif.get("id", "")
                n_title = notif.get("title", "")
                n_body = notif.get("body", notif.get("message", ""))
                n_time = notif.get("time", "")
                n_read = notif.get("read", False)
            else:
                n_id = _item_attr(notif, "id")
                n_title = _item_attr(notif, "title")
                n_body = _item_attr(notif, "body", _item_attr(notif, "message"))
                n_time = _item_attr(notif, "time")
                n_read = _item_attr(notif, "read", False)
            e_n_id = attr_text(str(n_id))
            e_n_title = conditional_escape(str(n_title))
            e_n_body = conditional_escape(str(n_body))
            e_n_time = conditional_escape(str(n_time))
            read_cls = "dj-notif-popover__item--read" if n_read else ""
            mark_attr = ""
            if not n_read:
                mark_attr = f' dj-click="{e_mark_read}" dj-value-id="{e_n_id}"'
            items_html.append(
                f'<div class="dj-notif-popover__item {read_cls}"{mark_attr}>'
                f'<div class="dj-notif-popover__item-title">{e_n_title}</div>'
                f'<div class="dj-notif-popover__item-body">{e_n_body}</div>'
                f'<div class="dj-notif-popover__item-time">{e_n_time}</div>'
                f"</div>"
            )

        panel_html = ""
        if is_open:
            empty = ""
            if not notifications:
                empty = '<div class="dj-notif-popover__empty">No notifications</div>'
            panel_html = (
                f'<div class="dj-notif-popover__panel">'
                f'<div class="dj-notif-popover__header">{e_title}</div>'
                f"{''.join(items_html)}{empty}"
                f"</div>"
            )

        return mark_safe(f'<div class="{cls}"{open_attr}>{bell_html}{panel_html}</div>')


@register.tag("notification_popover")
def do_notification_popover(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return NotificationPopoverNode(kwargs)


# ---------------------------------------------------------------------------
# AI Chat: Conversation Thread
# ---------------------------------------------------------------------------


class ConversationThreadNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        messages = kw.get("messages", [])
        stream_event = kw.get("stream_event", "new_message")
        streaming = kw.get("streaming", False)
        custom_class = kw.get("class", "")

        e_stream = attr_text(str(stream_event))
        e_class = attr_text(str(custom_class))

        cls = "dj-chat-thread"
        if e_class:
            cls += f" {e_class}"

        msgs_html = []
        prev_sender = None
        for msg in messages:
            if isinstance(msg, dict):
                sender = msg.get("sender", "user")
                name = msg.get("name", "")
                text = msg.get("text", "")
                time = msg.get("time", "")
            else:
                sender = _item_attr(msg, "sender", "user")
                name = _item_attr(msg, "name")
                text = _item_attr(msg, "text")
                time = _item_attr(msg, "time")

            e_name = conditional_escape(str(name))
            e_text = conditional_escape(str(text))
            e_time = conditional_escape(str(time))

            grouped = "dj-chat-msg--grouped" if sender == prev_sender else ""
            side = "dj-chat-msg--ai" if sender == "ai" else "dj-chat-msg--user"

            initials = str(name)[:1].upper() if name else "?"
            avatar = (
                f'<span class="dj-chat-avatar">{conditional_escape(initials)}</span>'
                if sender != prev_sender
                else '<span class="dj-chat-avatar dj-chat-avatar--hidden"></span>'
            )

            header = ""
            if sender != prev_sender:
                header = (
                    f'<div class="dj-chat-msg__header">'
                    f'<span class="dj-chat-msg__name">{e_name}</span>'
                    f'<span class="dj-chat-msg__time">{e_time}</span>'
                    f"</div>"
                )

            msgs_html.append(
                f'<div class="dj-chat-msg {side} {grouped}">'
                f"{avatar}"
                f'<div class="dj-chat-bubble">'
                f"{header}"
                f'<div class="dj-chat-msg__text">{e_text}</div>'
                f"</div></div>"
            )
            prev_sender = sender

        streaming_html = ""
        if streaming:
            streaming_html = (
                '<div class="dj-chat-msg dj-chat-msg--ai">'
                '<span class="dj-chat-avatar">&#8943;</span>'
                '<div class="dj-chat-bubble">'
                '<div class="dj-chat-typing">'
                '<span class="dj-chat-typing__dot"></span>'
                '<span class="dj-chat-typing__dot"></span>'
                '<span class="dj-chat-typing__dot"></span>'
                "</div></div></div>"
            )

        return mark_safe(
            f'<div class="{cls}" data-stream-event="{e_stream}">'
            f"{''.join(msgs_html)}{streaming_html}"
            f"</div>"
        )


@register.tag("conversation_thread")
def do_conversation_thread(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ConversationThreadNode(kwargs)


# ---------------------------------------------------------------------------
# AI Chat: Thinking Indicator
# ---------------------------------------------------------------------------


class ThinkingIndicatorNode(template.Node):
    VALID_STATUSES = {"thinking", "searching", "generating", "tool_use", "idle"}

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        status = kw.get("status", "thinking")
        label = kw.get("label", "")
        custom_class = kw.get("class", "")

        safe_status = status if status in self.VALID_STATUSES else "thinking"

        if safe_status == "idle":
            return ""

        e_label = conditional_escape(str(label)) if label else ""
        a_label = attr_text(label) if label else ""
        e_class = attr_text(str(custom_class))

        cls = f"dj-thinking dj-thinking--{safe_status}"
        if e_class:
            cls += f" {e_class}"

        if safe_status == "thinking":
            anim = (
                '<span class="dj-thinking__dots">'
                '<span class="dj-thinking__dot"></span>'
                '<span class="dj-thinking__dot"></span>'
                '<span class="dj-thinking__dot"></span>'
                "</span>"
            )
        elif safe_status == "searching":
            anim = '<span class="dj-thinking__pulse"></span>'
        elif safe_status == "generating":
            anim = '<span class="dj-thinking__cursor"></span>'
        else:
            anim = '<span class="dj-thinking__spinner"></span>'

        label_html = f'<span class="dj-thinking__label">{e_label}</span>' if e_label else ""

        return mark_safe(
            f'<div class="{cls}" role="status" aria-label="{a_label or safe_status}">'
            f"{anim}{label_html}"
            f"</div>"
        )


@register.tag("thinking_indicator")
def do_thinking_indicator(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ThinkingIndicatorNode(kwargs)


# ---------------------------------------------------------------------------
# AI Chat: Multimodal Input
# ---------------------------------------------------------------------------


class MultimodalInputNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        name = kw.get("name", "message")
        event = kw.get("event", "send")
        placeholder = kw.get("placeholder", "Type a message...")
        accept_files = kw.get("accept_files", False)
        accept_voice = kw.get("accept_voice", False)
        file_accept = kw.get("file_accept", "*/*")
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")

        e_name = attr_text(str(name))
        e_event = attr_text(str(event))
        e_placeholder = attr_text(str(placeholder))
        e_accept = attr_text(str(file_accept))
        e_class = attr_text(str(custom_class))
        disabled_attr = " disabled" if disabled else ""

        cls = "dj-mminput"
        if disabled:
            cls += " dj-mminput--disabled"
        if e_class:
            cls += f" {e_class}"

        textarea = (
            f'<textarea class="dj-mminput__text" name="{e_name}" '
            f'placeholder="{e_placeholder}" rows="1"{disabled_attr}></textarea>'
        )

        file_btn = ""
        if accept_files:
            file_btn = (
                f'<label class="dj-mminput__btn dj-mminput__file-btn" title="Attach file">'
                f'<input type="file" accept="{e_accept}" hidden{disabled_attr}>'
                f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                f'stroke-width="2" width="18" height="18">'
                f'<path d="M21.44 11.05l-9.19 9.19a6 6 0 01-8.49-8.49l9.19-9.19a4 4 0 015.66 5.66l-9.2 9.19a2 2 0 01-2.83-2.83l8.49-8.48"/>'
                f"</svg></label>"
            )

        voice_btn = ""
        if accept_voice:
            voice_btn = (
                f'<button type="button" class="dj-mminput__btn dj-mminput__voice-btn" '
                f'title="Voice input"{disabled_attr}>'
                f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                f'stroke-width="2" width="18" height="18">'
                f'<path d="M12 1a3 3 0 00-3 3v8a3 3 0 006 0V4a3 3 0 00-3-3z"/>'
                f'<path d="M19 10v2a7 7 0 01-14 0v-2"/>'
                f'<line x1="12" y1="19" x2="12" y2="23"/>'
                f'<line x1="8" y1="23" x2="16" y2="23"/>'
                f"</svg></button>"
            )

        send_btn = (
            f'<button type="button" class="dj-mminput__btn dj-mminput__send-btn" '
            f'dj-click="{e_event}" title="Send"{disabled_attr}>'
            f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="2" width="18" height="18">'
            f'<line x1="22" y1="2" x2="11" y2="13"/>'
            f'<polygon points="22 2 15 22 11 13 2 9 22 2"/>'
            f"</svg></button>"
        )

        return mark_safe(f'<div class="{cls}">{file_btn}{voice_btn}{textarea}{send_btn}</div>')


@register.tag("multimodal_input")
def do_multimodal_input(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return MultimodalInputNode(kwargs)


# ---------------------------------------------------------------------------
# AI Chat: Feedback Widget
# ---------------------------------------------------------------------------


class FeedbackWidgetNode(template.Node):
    VALID_MODES = {"thumbs", "stars", "emoji"}

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        event = kw.get("event", "rate_response")
        mode = kw.get("mode", "thumbs")
        value = kw.get("value", None)
        custom_class = kw.get("class", "")

        if mode not in self.VALID_MODES:
            mode = "thumbs"

        e_class = attr_text(str(custom_class))

        cls = f"dj-feedback dj-feedback--{mode}"
        if e_class:
            cls += f" {e_class}"

        if mode == "thumbs":
            buttons = self._render_thumbs(event, value)
        elif mode == "stars":
            buttons = self._render_stars(event, value)
        else:
            buttons = self._render_emoji(event, value)

        return mark_safe(f'<div class="{cls}" role="group" aria-label="Feedback">{buttons}</div>')

    def _render_thumbs(self, event: Any, value: Any) -> Any:
        e_event = attr_text(str(event))  # escaped where it is written (#3845)
        up_cls = "dj-feedback__btn--active" if value == "up" else ""
        down_cls = "dj-feedback__btn--active" if value == "down" else ""
        return (
            f'<button class="dj-feedback__btn {up_cls}" '
            f'dj-click="{e_event}" dj-value-value="up" aria-label="Thumbs up">'
            f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="2" width="18" height="18">'
            f'<path d="M14 9V5a3 3 0 00-3-3l-4 9v11h11.28a2 2 0 002-1.7l1.38-9a2 2 0 00-2-2.3H14z"/>'
            f'<path d="M7 22H4a2 2 0 01-2-2v-7a2 2 0 012-2h3"/>'
            f"</svg></button>"
            f'<button class="dj-feedback__btn {down_cls}" '
            f'dj-click="{e_event}" dj-value-value="down" aria-label="Thumbs down">'
            f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="2" width="18" height="18">'
            f'<path d="M10 15v4a3 3 0 003 3l4-9V2H5.72a2 2 0 00-2 1.7l-1.38 9a2 2 0 002 2.3H10z"/>'
            f'<path d="M17 2h2.67A2.31 2.31 0 0122 4v7a2.31 2.31 0 01-2.33 2H17"/>'
            f"</svg></button>"
        )

    def _render_stars(self, event: Any, value: Any) -> Any:
        e_event = attr_text(str(event))  # escaped where it is written (#3845)
        parts = []
        current = int(value) if value and str(value).isdigit() else 0
        for i in range(1, 6):
            active = "dj-feedback__star--active" if i <= current else ""
            fill = "currentColor" if i <= current else "none"
            parts.append(
                f'<button class="dj-feedback__btn dj-feedback__star {active}" '
                f'dj-click="{e_event}" dj-value-value="{i}" aria-label="{i} star">'
                f'<svg viewBox="0 0 24 24" fill="{fill}" stroke="currentColor" '
                f'stroke-width="2" width="18" height="18">'
                f'<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>'
                f"</svg></button>"
            )
        return "".join(parts)

    def _render_emoji(self, event: Any, value: Any) -> Any:
        e_event = attr_text(str(event))  # escaped where it is written (#3845)
        emojis = [
            ("\U0001f44d", "thumbs_up"),
            ("\u2764\ufe0f", "heart"),
            ("\U0001f60a", "smile"),
            ("\U0001f914", "thinking"),
            ("\U0001f44e", "thumbs_down"),
        ]
        parts = []
        for emoji, val in emojis:
            active = "dj-feedback__btn--active" if value == val else ""
            e_val = attr_text(val)
            parts.append(
                f'<button class="dj-feedback__btn {active}" '
                f'dj-click="{e_event}" dj-value-value="{e_val}" aria-label="{e_val}">'
                f"{emoji}</button>"
            )
        return "".join(parts)


@register.tag("feedback")
def do_feedback(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return FeedbackWidgetNode(kwargs)


# ---------------------------------------------------------------------------
# AI Trust: Approval Gate
# ---------------------------------------------------------------------------


class ApprovalGateNode(template.Node):
    VALID_RISKS = {"low", "medium", "high", "critical"}

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        message = kw.get("message", "")
        risk = kw.get("risk", "medium")
        approve_event = kw.get("approve_event", "approve")
        reject_event = kw.get("reject_event", "reject")
        approve_label = kw.get("approve_label", "Approve")
        reject_label = kw.get("reject_label", "Reject")
        custom_class = kw.get("class", "")

        if risk not in self.VALID_RISKS:
            risk = "medium"

        e_msg = conditional_escape(str(message))
        e_approve_evt = attr_text(str(approve_event))
        e_reject_evt = attr_text(str(reject_event))
        e_approve_lbl = conditional_escape(str(approve_label))
        e_reject_lbl = conditional_escape(str(reject_label))
        e_class = attr_text(str(custom_class))

        cls = f"dj-approval dj-approval--{risk}"
        if e_class:
            cls += f" {e_class}"

        risk_label = risk.capitalize()

        if risk in ("high", "critical"):
            icon = (
                '<svg class="dj-approval__icon" viewBox="0 0 24 24" fill="none" '
                'stroke="currentColor" stroke-width="2" width="20" height="20">'
                '<path d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/>'
                '<path d="M12 9v4M12 17h.01"/></svg>'
            )
        else:
            icon = (
                '<svg class="dj-approval__icon" viewBox="0 0 24 24" fill="none" '
                'stroke="currentColor" stroke-width="2" width="20" height="20">'
                '<circle cx="12" cy="12" r="10"/>'
                '<path d="M12 16v-4M12 8h.01"/></svg>'
            )

        return mark_safe(
            f'<div class="{cls}" role="alert">'
            f'<div class="dj-approval__header">'
            f"{icon}"
            f'<span class="dj-approval__risk">{risk_label} Risk</span>'
            f"</div>"
            f'<div class="dj-approval__message">{e_msg}</div>'
            f'<div class="dj-approval__actions">'
            f'<button class="dj-approval__btn dj-approval__btn--reject" '
            f'dj-click="{e_reject_evt}">{e_reject_lbl}</button>'
            f'<button class="dj-approval__btn dj-approval__btn--approve" '
            f'dj-click="{e_approve_evt}">{e_approve_lbl}</button>'
            f"</div>"
            f"</div>"
        )


@register.tag("approval_gate")
def do_approval_gate(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ApprovalGateNode(kwargs)


# ---------------------------------------------------------------------------
# AI Trust: Source Citation
# ---------------------------------------------------------------------------


class SourceCitationNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        index = kw.get("index", 1)
        title = kw.get("title", "")
        url = kw.get("url", "")
        relevance = kw.get("relevance", None)
        custom_class = kw.get("class", "")

        try:
            idx = int(index)
        except (ValueError, TypeError):
            idx = 1

        e_title = conditional_escape(str(title)) if title else ""
        e_url = safe_url(str(url)) if url else ""
        e_class = attr_text(str(custom_class))

        cls = "dj-citation"
        if e_class:
            cls += f" {e_class}"

        popover_parts = []
        if e_title:
            popover_parts.append(f'<span class="dj-citation__title">{e_title}</span>')
        if e_url:
            popover_parts.append(
                f'<a class="dj-citation__url" href="{e_url}" '
                f'target="_blank" rel="noopener noreferrer">{e_url}</a>'
            )
        if relevance is not None:
            try:
                pct = min(100, max(0, float(relevance) * 100))
                popover_parts.append(
                    f'<span class="dj-citation__relevance">Relevance: {pct:.0f}%</span>'
                )
            except (ValueError, TypeError):
                # Relevance is optional; skip if not coercible to float.
                pass

        popover_html = "".join(popover_parts)

        return mark_safe(
            f'<span class="{cls}" tabindex="0">'
            f'<sup class="dj-citation__marker">[{idx}]</sup>'
            f'<span class="dj-citation__popover">{popover_html}</span>'
            f"</span>"
        )


@register.tag("source_citation")
def do_source_citation(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return SourceCitationNode(kwargs)


# ---------------------------------------------------------------------------
# AI Trust: Model Selector
# ---------------------------------------------------------------------------


class ModelSelectorNode(template.Node):
    TIER_LABELS = {
        "free": "Free",
        "standard": "Standard",
        "premium": "Premium",
        "enterprise": "Enterprise",
    }

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        name = kw.get("name", "model")
        options = kw.get("options", [])
        value = str(kw.get("value", "")) if kw.get("value") else ""
        event = kw.get("event", "select_model")
        placeholder = kw.get("placeholder", "Select a model...")
        disabled = kw.get("disabled", False)
        label = kw.get("label", "")
        custom_class = kw.get("class", "")

        e_name = attr_text(str(name))
        e_event = attr_text(str(event or name))
        e_placeholder = conditional_escape(str(placeholder))
        e_class = attr_text(str(custom_class))
        disabled_attr = " disabled" if disabled else ""
        disabled_cls = " dj-model-sel--disabled" if disabled else ""

        cls = f"dj-model-sel{disabled_cls}"
        if e_class:
            cls += f" {e_class}"

        if not isinstance(options, list):
            options = []

        selected_opt = None
        for opt in options:
            if isinstance(opt, dict) and str(opt.get("value", "")) == value:
                selected_opt = opt
                break

        if selected_opt:
            selected_html = self._option_inner(selected_opt)
        else:
            selected_html = f'<span class="dj-model-sel__placeholder">{e_placeholder}</span>'

        opt_parts = []
        for opt in options:
            if not isinstance(opt, dict):
                continue
            ov = str(opt.get("value", ""))
            active_cls = " dj-model-sel__opt--active" if ov == value else ""
            inner = self._option_inner(opt)
            opt_parts.append(
                f'<div class="dj-model-sel__opt{active_cls}" '
                f'dj-value-value="{attr_text(ov)}" '
                f'dj-click="{e_event}" '
                f'role="option" aria-selected="{"true" if ov == value else "false"}">'
                f"{inner}</div>"
            )

        label_html = ""
        if label:
            label_html = (
                f'<label class="dj-model-sel__label">{conditional_escape(str(label))}</label>'
            )

        return mark_safe(
            f'<div class="{cls}">'
            f"{label_html}"
            f'<input type="hidden" name="{e_name}" value="{attr_text(value)}">'
            f'<div class="dj-model-sel__trigger" tabindex="0" role="combobox" '
            f'aria-expanded="false" aria-haspopup="listbox"{disabled_attr}>'
            f"{selected_html}"
            f'<span class="dj-model-sel__chevron">&#9662;</span>'
            f"</div>"
            f'<div class="dj-model-sel__dropdown" role="listbox">'
            f"{''.join(opt_parts)}"
            f"</div></div>"
        )

    def _option_inner(self, opt: Any) -> Any:
        label = conditional_escape(str(opt.get("label", "")))
        desc = conditional_escape(str(opt.get("description", ""))) if opt.get("description") else ""
        ctx_win = (
            conditional_escape(str(opt.get("context_window", "")))
            if opt.get("context_window")
            else ""
        )
        tier = str(opt.get("tier", "")).lower()
        tier_label = (
            conditional_escape(self.TIER_LABELS.get(tier, tier.capitalize())) if tier else ""
        )

        parts = [f'<span class="dj-model-sel__name">{label}</span>']
        if desc:
            parts.append(f'<span class="dj-model-sel__desc">{desc}</span>')

        meta = []
        if ctx_win:
            meta.append(f'<span class="dj-model-sel__ctx">{ctx_win}</span>')
        if tier_label:
            safe_tier = attr_text(tier)
            meta.append(
                f'<span class="dj-model-sel__tier dj-model-sel__tier--{safe_tier}">'
                f"{tier_label}</span>"
            )
        if meta:
            parts.append(f'<span class="dj-model-sel__meta">{"".join(meta)}</span>')

        return f'<span class="dj-model-sel__info">{"".join(parts)}</span>'


@register.tag("model_selector")
def do_model_selector(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ModelSelectorNode(kwargs)


# ---------------------------------------------------------------------------
# AI Trust: Token Counter
# ---------------------------------------------------------------------------


class TokenCounterNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        try:
            current = int(kw.get("current", 0))
        except (ValueError, TypeError):
            current = 0
        try:
            max_tokens = int(kw.get("max", 4096))
        except (ValueError, TypeError):
            max_tokens = 4096

        label = kw.get("label", None)
        show_label = kw.get("show_label", True)
        custom_class = kw.get("class", "")

        e_class = attr_text(str(custom_class))

        if max_tokens <= 0:
            pct = 0.0
        else:
            pct = min(100.0, max(0.0, (current / max_tokens) * 100))

        if pct >= 85:
            threshold = "dj-token--danger"
        elif pct >= 60:
            threshold = "dj-token--warn"
        else:
            threshold = "dj-token--ok"

        cls = f"dj-token {threshold}"
        if e_class:
            cls += f" {e_class}"

        label_html = ""
        if show_label:
            if label:
                display_label = conditional_escape(str(label))
            else:
                display_label = f"{current:,} / {max_tokens:,}"
            label_html = f'<span class="dj-token__label">{display_label}</span>'

        return mark_safe(
            f'<div class="{cls}" role="meter" '
            f'aria-valuenow="{current}" aria-valuemin="0" aria-valuemax="{max_tokens}" '
            f'aria-label="Token usage">'
            f"{label_html}"
            f'<div class="dj-token__track">'
            # The fill's width is a class, as `{% progress %}` draws it (#3969): a
            # `style-src` without 'unsafe-inline' refuses `style="width:N%"` (#3979).
            f'<div class="dj-token__bar dj-progress-w-{round(min(max(pct, 0), 100))}"></div>'
            f"</div>"
            f"</div>"
        )


@register.tag("token_counter")
def do_token_counter(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return TokenCounterNode(kwargs)


# ---------------------------------------------------------------------------
# Collaboration: Chat Bubble
# ---------------------------------------------------------------------------


class ChatBubbleNode(template.Node):
    VALID_STATUSES = {"sending", "sent", "delivered", "read", "error"}

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        message = kw.get("message", {})
        custom_class = kw.get("class", "")

        if not isinstance(message, dict):
            message = {}

        sender = message.get("sender", "user")
        name = message.get("name", "")
        text = message.get("text", "")
        time_str = message.get("time", "")
        avatar_src = message.get("avatar", "")
        status = message.get("status", "")

        e_name = conditional_escape(str(name))
        e_text = conditional_escape(str(text))
        e_time = conditional_escape(str(time_str))
        e_avatar = data_url_attr(avatar_src, image=True)
        e_class = attr_text(str(custom_class))

        side = "dj-bubble--user" if sender == "user" else "dj-bubble--other"
        cls = f"dj-bubble {side}"
        if e_class:
            cls += f" {e_class}"

        # Avatar
        initials = conditional_escape(
            "".join(w[0].upper() for w in str(name).split()[:2] if w) or "?"
        )
        if e_avatar:
            avatar_html = (
                f'<span class="dj-bubble__avatar">'
                f'<img src="{e_avatar}" alt="{attr_text(name)}" class="dj-bubble__avatar-img">'
                f"</span>"
            )
        else:
            avatar_html = (
                f'<span class="dj-bubble__avatar dj-bubble__avatar--initials">{initials}</span>'
            )

        # Status
        status_html = ""
        if status and status in self.VALID_STATUSES:
            e_status = attr_text(str(status))
            status_icons = {
                "sending": "&#8987;",
                "sent": "&#10003;",
                "delivered": "&#10003;&#10003;",
                "read": "&#10003;&#10003;",
                "error": "&#9888;",
            }
            icon = status_icons.get(status, "")
            status_html = (
                f'<span class="dj-bubble__status dj-bubble__status--{e_status}" '
                f'aria-label="{e_status}">{icon}</span>'
            )

        # Header
        header_html = ""
        if e_name or e_time:
            name_part = f'<span class="dj-bubble__name">{e_name}</span>' if e_name else ""
            time_part = f'<span class="dj-bubble__time">{e_time}</span>' if e_time else ""
            header_html = f'<div class="dj-bubble__header">{name_part}{time_part}</div>'

        # Footer
        footer_html = ""
        if status_html:
            footer_html = f'<div class="dj-bubble__footer">{status_html}</div>'

        return mark_safe(
            f'<div class="{cls}">'
            f"{avatar_html}"
            f'<div class="dj-bubble__content">'
            f"{header_html}"
            f'<div class="dj-bubble__text">{e_text}</div>'
            f"{footer_html}"
            f"</div>"
            f"</div>"
        )


@register.tag("chat_bubble")
def do_chat_bubble(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return ChatBubbleNode(kwargs)


# ---------------------------------------------------------------------------
# Collaboration: Presence Avatars
# ---------------------------------------------------------------------------


class PresenceAvatarsNode(template.Node):
    VALID_STATUSES = {"online", "away", "busy", "offline"}

    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        users = kw.get("users", [])
        max_display = int(kw.get("max", 5))
        custom_class = kw.get("class", "")

        if not isinstance(users, list):
            users = []

        e_class = attr_text(str(custom_class))

        visible = users[:max_display]
        overflow = len(users) - max_display

        parts = []
        for i, user in enumerate(visible):
            if isinstance(user, dict):
                name = user.get("name", "")
                src = user.get("avatar", "") or user.get("src", "")
                status = user.get("status", "online")
            else:
                name = str(user)
                src = ""
                status = "online"

            e_name = attr_text(name)  # only in title= / alt=
            e_src = data_url_attr(src, image=True)
            safe_status = status if status in self.VALID_STATUSES else "online"
            initials = conditional_escape(
                "".join(w[0].upper() for w in str(name).split()[:2] if w) or "?"
            )
            z = len(visible) - i

            if e_src:
                avatar_inner = f'<img src="{e_src}" alt="{e_name}" class="dj-presence__img">'
            else:
                avatar_inner = f'<span class="dj-presence__initials">{initials}</span>'

            dot = f'<span class="dj-presence__dot dj-presence__dot--{safe_status}"></span>'

            parts.append(
                f'<span class="dj-presence__item" title="{e_name}"'
                f"{style_attrs(z_index=z)}>"
                f"{avatar_inner}{dot}"
                f"</span>"
            )

        if overflow > 0:
            parts.append(
                f'<span class="dj-presence__item dj-presence__overflow">+{overflow}</span>'
            )

        cls = "dj-presence"
        if e_class:
            cls += f" {e_class}"

        total = len(users)
        label = f"{total} user{'s' if total != 1 else ''} present"

        return mark_safe(
            f'<div class="{cls}" role="group" aria-label="{label}">{"".join(parts)}</div>'
        )


@register.tag("presence_avatars")
def do_presence_avatars(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return PresenceAvatarsNode(kwargs)


# ---------------------------------------------------------------------------
# Collaboration: Mentions Input
# ---------------------------------------------------------------------------


class MentionsInputNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        name = kw.get("name", "message")
        users = kw.get("users", [])
        event = kw.get("event", "send")
        placeholder = kw.get("placeholder", "Type @ to mention...")
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")

        if not isinstance(users, list):
            users = []

        e_name = attr_text(str(name))
        e_event = attr_text(str(event))
        e_placeholder = attr_text(str(placeholder))
        e_class = attr_text(str(custom_class))
        disabled_attr = " disabled" if disabled else ""

        cls = "dj-mentions"
        if disabled:
            cls += " dj-mentions--disabled"
        if e_class:
            cls += f" {e_class}"

        # Render suggestion items
        items_html = []
        for user in users:
            if not isinstance(user, dict):
                continue
            uid = attr_text(user.get("id", ""))  # only in data-user-id=
            uname = conditional_escape(str(user.get("name", "")))
            uname_attr = attr_text(user.get("name", ""))  # alt= / data-user-name=
            avatar_src = data_url_attr(user.get("avatar", ""), image=True)

            initials = (
                conditional_escape(
                    "".join(w[0].upper() for w in str(user.get("name", "")).split()[:2] if w)
                )
                or "?"
            )

            if avatar_src:
                avatar_html = (
                    f'<img src="{avatar_src}" alt="{uname_attr}" class="dj-mentions__avatar-img">'
                )
            else:
                avatar_html = f'<span class="dj-mentions__avatar-initials">{initials}</span>'

            items_html.append(
                f'<li class="dj-mentions__item" data-user-id="{uid}" '
                f'data-user-name="{uname_attr}" role="option">'
                f'<span class="dj-mentions__avatar">{avatar_html}</span>'
                f'<span class="dj-mentions__name">{uname}</span>'
                f"</li>"
            )

        users_json = attr_text(_json.dumps(users, default=str))

        return mark_safe(
            f'<div class="{cls}" dj-hook="MentionsInput" '
            f'data-users="{users_json}">'
            f'<input type="text" class="dj-mentions__input" name="{e_name}" '
            f'placeholder="{e_placeholder}" autocomplete="off"{disabled_attr} '
            f'dj-keydown.enter="{e_event}">'
            f'<ul class="dj-mentions__dropdown" role="listbox">'
            f"{''.join(items_html)}"
            f"</ul>"
            f"</div>"
        )


@register.tag("mentions_input")
def do_mentions_input(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return MentionsInputNode(kwargs)


# ---------------------------------------------------------------------------
# Expandable Text (#118)
# ---------------------------------------------------------------------------


class ExpandableTextNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        max_lines = int(kw.get("max_lines", 3))
        expanded = kw.get("expanded", False)
        toggle_event = kw.get("toggle_event", "toggle_expand")
        more_label = kw.get("more_label", "Read more")
        less_label = kw.get("less_label", "Show less")
        custom_class = kw.get("class", "")

        content = self.nodelist.render(context)
        e_event = attr_text(str(toggle_event))
        e_more = conditional_escape(str(more_label))
        e_less = conditional_escape(str(less_label))
        e_class = attr_text(str(custom_class))

        cls = "dj-expandable-text"
        if expanded:
            cls += " dj-expandable-text--expanded"
        if e_class:
            cls += f" {e_class}"

        if expanded:
            style = ""
            label = e_less
        else:
            style = style_attrs(
                {
                    "-webkit-line-clamp": max_lines,
                    "display": "-webkit-box",
                    "-webkit-box-orient": "vertical",
                    "overflow": "hidden",
                }
            )
            label = e_more

        return mark_safe(
            f'<div class="{cls}">'
            f'<div class="dj-expandable-text__content"{style}>{content}</div>'
            f'<button class="dj-expandable-text__toggle" dj-click="{e_event}"'
            f"{_cid(kw.get('component_id'))}>"
            f"{label}</button>"
            f"</div>"
        )


@register.tag("expandable_text")
def do_expandable_text(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endexpandable_text",))
    parser.delete_first_token()
    return ExpandableTextNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Truncated List (#150)
# ---------------------------------------------------------------------------


class TruncatedListNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        items = kw.get("items", [])
        max_count = int(kw.get("max", 3))
        expanded = kw.get("expanded", False)
        toggle_event = kw.get("toggle_event", "toggle_list")
        overflow_label = kw.get("overflow_label", "+{count} more")
        custom_class = kw.get("class", "")

        if not isinstance(items, (list, tuple)):
            items = []

        e_class = attr_text(str(custom_class))
        cls = "dj-truncated-list"
        if expanded:
            cls += " dj-truncated-list--expanded"
        if e_class:
            cls += f" {e_class}"

        total = len(items)
        visible = items if expanded else items[:max_count]
        hidden_count = max(0, total - max_count)

        items_html = []
        for item in visible:
            if isinstance(item, dict):
                label = conditional_escape(str(item.get("label", item.get("name", ""))))
            else:
                label = conditional_escape(str(item))
            items_html.append(f'<span class="dj-truncated-list__item">{label}</span>')

        overflow_html = ""
        if hidden_count > 0:
            e_event = attr_text(str(toggle_event))
            if expanded:
                overflow_text = conditional_escape("Show less")
            else:
                overflow_text = conditional_escape(
                    str(overflow_label).replace("{count}", str(hidden_count))
                )
            overflow_html = (
                f'<button class="dj-truncated-list__overflow" dj-click="{e_event}"'
                f"{_cid(kw.get('component_id'))}>"
                f"{overflow_text}</button>"
            )

        return mark_safe(
            f'<div class="{cls}" role="list">{"".join(items_html)}{overflow_html}</div>'
        )


@register.tag("truncated_list")
def do_truncated_list(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return TruncatedListNode(kwargs)


# ---------------------------------------------------------------------------
# Inline Markdown Preview (#169)
# ---------------------------------------------------------------------------


class MarkdownTextareaNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        name = kw.get("name", "content")
        value = kw.get("value", "")
        preview = kw.get("preview", False)
        toggle_event = kw.get("toggle_event", "toggle_preview")
        placeholder = kw.get("placeholder", "Write markdown here...")
        rows = int(kw.get("rows", 6))
        disabled = kw.get("disabled", False)
        custom_class = kw.get("class", "")

        e_name = attr_text(str(name))
        e_value = conditional_escape(str(value))
        a_value = attr_text(str(value))
        e_event = attr_text(str(toggle_event))
        e_placeholder = attr_text(str(placeholder))
        e_class = attr_text(str(custom_class))
        disabled_attr = " disabled" if disabled else ""

        cls = "dj-md-textarea"
        if preview:
            cls += " dj-md-textarea--preview"
        if e_class:
            cls += f" {e_class}"

        write_active = "" if preview else " dj-md-textarea__tab--active"
        preview_active = " dj-md-textarea__tab--active" if preview else ""
        cid_attr = _cid(kw.get("component_id"))

        toolbar = (
            f'<div class="dj-md-textarea__toolbar">'
            f'<button type="button" class="dj-md-textarea__tab{write_active}" '
            f'dj-click="{e_event}"{cid_attr} dj-value-mode="write">Write</button>'
            f'<button type="button" class="dj-md-textarea__tab{preview_active}" '
            f'dj-click="{e_event}"{cid_attr} dj-value-mode="preview">Preview</button>'
            f"</div>"
        )

        if preview:
            body = (
                f'<div class="dj-md-textarea__preview" data-raw="{a_value}">'
                f"{e_value}</div>"
                f'<input type="hidden" name="{e_name}" value="{a_value}">'
            )
        else:
            body = (
                f'<textarea class="dj-md-textarea__input" name="{e_name}" '
                f'rows="{rows}" placeholder="{e_placeholder}"{disabled_attr}>'
                f"{e_value}</textarea>"
            )

        return mark_safe(f'<div class="{cls}" dj-hook="MarkdownTextarea">{toolbar}{body}</div>')


@register.tag("markdown_textarea")
def do_markdown_textarea(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return MarkdownTextareaNode(kwargs)


# ---------------------------------------------------------------------------
# Skeleton Factory (#144)
# ---------------------------------------------------------------------------


class SkeletonForNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        component = kw.get("component", "text")
        columns = int(kw.get("columns", 4))
        rows = int(kw.get("rows", 5))
        custom_class = kw.get("class", "")

        e_class = attr_text(str(custom_class))
        cls = "dj-skeleton"
        if e_class:
            cls += f" {e_class}"

        supported = {"data_table", "card", "list", "text"}
        if component not in supported:
            component = "text"

        if component == "data_table":
            return mark_safe(self._render_table(cls, columns, rows))
        elif component == "card":
            return mark_safe(self._render_card(cls))
        elif component == "list":
            return mark_safe(self._render_list(cls, rows))
        else:
            return mark_safe(self._render_text(cls, rows))

    def _render_table(self, cls: Any, cols: Any, rows: Any) -> Any:
        header_cells = "".join(
            '<th><span class="dj-skeleton__line dj-skeleton__pulse dj-progress-w-70">'
            "&nbsp;</span></th>"
            for _ in range(cols)
        )
        header = f"<thead><tr>{header_cells}</tr></thead>"
        body_rows = []
        for _ in range(rows):
            cells = "".join(
                '<td><span class="dj-skeleton__line dj-skeleton__pulse">&nbsp;</span></td>'
                for _ in range(cols)
            )
            body_rows.append(f"<tr>{cells}</tr>")
        body = f"<tbody>{''.join(body_rows)}</tbody>"
        return (
            f'<div class="{cls} dj-skeleton--data-table" '
            f'role="status" aria-label="Loading">'
            f'<table class="dj-skeleton__table">{header}{body}</table>'
            f"</div>"
        )

    def _render_card(self, cls: Any) -> Any:
        return (
            f'<div class="{cls} dj-skeleton--card" '
            f'role="status" aria-label="Loading">'
            f'<div class="dj-skeleton__card-image dj-skeleton__pulse">&nbsp;</div>'
            f'<div class="dj-skeleton__card-body">'
            f'<span class="dj-skeleton__line dj-skeleton__pulse dj-progress-w-60">'
            f"&nbsp;</span>"
            f'<span class="dj-skeleton__line dj-skeleton__pulse dj-progress-w-90">'
            f"&nbsp;</span>"
            f'<span class="dj-skeleton__line dj-skeleton__pulse dj-progress-w-40">'
            f"&nbsp;</span>"
            f"</div></div>"
        )

    def _render_list(self, cls: Any, rows: Any) -> Any:
        items = []
        for _ in range(rows):
            items.append(
                '<div class="dj-skeleton__list-item">'
                '<span class="dj-skeleton__circle dj-skeleton__pulse">&nbsp;</span>'
                '<span class="dj-skeleton__line dj-skeleton__pulse dj-progress-w-80">'
                "&nbsp;</span>"
                "</div>"
            )
        return (
            f'<div class="{cls} dj-skeleton--list" '
            f'role="status" aria-label="Loading">'
            f"{''.join(items)}</div>"
        )

    def _render_text(self, cls: Any, rows: Any) -> Any:
        widths = [95, 85, 90, 70, 80, 60, 75, 88, 65, 92]
        lines = []
        for i in range(rows):
            w = widths[i % len(widths)]
            lines.append(
                f'<span class="dj-skeleton__line dj-skeleton__pulse dj-progress-w-{w}">'
                f"&nbsp;</span>"
            )
        return (
            f'<div class="{cls} dj-skeleton--text" '
            f'role="status" aria-label="Loading">'
            f"{''.join(lines)}</div>"
        )


@register.tag("skeleton_for")
def do_skeleton_for(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return SkeletonForNode(kwargs)


# ---------------------------------------------------------------------------
# Content Loader / Suspense (#152)
# ---------------------------------------------------------------------------


class AwaitNode(template.Node):
    def __init__(self, nodelist: Any, kwargs: Any) -> None:
        self.nodelist = nodelist
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        loading_event = kw.get("loading_event", "data_loaded")
        loaded = kw.get("loaded", False)
        error = kw.get("error", "")
        error_event = kw.get("error_event", "")
        custom_class = kw.get("class", "")

        e_event = attr_text(str(loading_event))
        e_class = attr_text(str(custom_class))

        cls = "dj-content-loader"
        if loaded:
            cls += " dj-content-loader--loaded"
        if error:
            cls += " dj-content-loader--error"
        if e_class:
            cls += f" {e_class}"

        if error:
            e_error = conditional_escape(str(error))
            retry_html = ""
            if error_event:
                e_retry = attr_text(str(error_event))
                retry_html = (
                    f'<button class="dj-content-loader__retry" dj-click="{e_retry}">Retry</button>'
                )
            return mark_safe(
                f'<div class="{cls}" data-loading-event="{e_event}">'
                f'<div class="dj-content-loader__error" role="alert">'
                f'<span class="dj-content-loader__error-msg">{e_error}</span>'
                f"{retry_html}</div></div>"
            )

        # Render child nodes — for loaded state these are the actual content,
        # for loading state they are the placeholder (e.g. skeleton_for)
        inner = self.nodelist.render(context)

        if loaded:
            return mark_safe(
                f'<div class="{cls}" data-loading-event="{e_event}">'
                f'<div class="dj-content-loader__content">{inner}</div>'
                f"</div>"
            )

        return mark_safe(
            f'<div class="{cls}" data-loading-event="{e_event}" '
            f'role="status" aria-label="Loading">'
            f'<div class="dj-content-loader__placeholder">{inner}</div>'
            f"</div>"
        )


@register.tag("await")
def do_await(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    nodelist = parser.parse(("endawait",))
    parser.delete_first_token()
    return AwaitNode(nodelist, kwargs)


# ---------------------------------------------------------------------------
# Time Picker
# ---------------------------------------------------------------------------


class TimePickerNode(template.Node):
    def __init__(self, kwargs: Any) -> None:
        self.kwargs = kwargs

    def render(self, context: Any) -> SafeString:
        kw = {k: _resolve(v, context) for k, v in self.kwargs.items()}
        name = kw.get("name", "time")
        value = kw.get("value", "")
        event = kw.get("event", "")
        format_24h = kw.get("format_24h", False)
        step = kw.get("step", 1)
        disabled = kw.get("disabled", False)
        label = kw.get("label", "")
        custom_class = kw.get("class", "")

        e_name = escape(str(name))
        e_value = escape(str(value))
        e_event = escape(str(event)) if event else ""
        e_label = conditional_escape(str(label)) if label else ""
        e_class = escape(str(custom_class))

        classes = ["dj-time-picker"]
        if disabled:
            classes.append("dj-time-picker--disabled")
        if e_class:
            classes.append(e_class)
        class_str = " ".join(classes)

        # Parse time
        hour, minute = 0, 0
        if value:
            parts = str(value).split(":")
            try:
                hour = int(parts[0])
                minute = int(parts[1]) if len(parts) > 1 else 0
            except (ValueError, IndexError):
                # Malformed time string; fall back to hour=0, minute=0 defaults above.
                pass

        parts_html = []
        if e_label:
            parts_html.append(
                f'<label class="dj-time-picker__label" for="{e_name}">{e_label}</label>'
            )

        event_attr = f' dj-change="{e_event}"' if e_event else ""
        disabled_attr = " disabled" if disabled else ""

        parts_html.append(f'<input type="hidden" name="{e_name}" value="{e_value}"{event_attr}>')
        parts_html.append('<div class="dj-time-picker__controls">')

        # Hour select
        hour_options = []
        if format_24h:
            for h in range(24):
                sel = " selected" if h == hour else ""
                hour_options.append(f'<option value="{h}"{sel}>{h:02d}</option>')
        else:
            display_hour = hour % 12 or 12
            for h in range(1, 13):
                sel = " selected" if h == display_hour else ""
                hour_options.append(f'<option value="{h}"{sel}>{h}</option>')

        parts_html.append(
            f'<select class="dj-time-picker__hour" aria-label="Hour"{disabled_attr}>'
            f"{''.join(hour_options)}</select>"
        )
        parts_html.append('<span class="dj-time-picker__separator">:</span>')

        # Minute select
        try:
            step_val = max(1, int(step))
        except (ValueError, TypeError):
            step_val = 1
        minute_options = []
        for m in range(0, 60, step_val):
            sel = " selected" if m == minute else ""
            minute_options.append(f'<option value="{m}"{sel}>{m:02d}</option>')

        parts_html.append(
            f'<select class="dj-time-picker__minute" aria-label="Minute"{disabled_attr}>'
            f"{''.join(minute_options)}</select>"
        )

        # AM/PM toggle
        if not format_24h:
            is_pm = hour >= 12
            parts_html.append(
                f'<select class="dj-time-picker__period" aria-label="AM/PM"{disabled_attr}>'
                f'<option value="AM"{"" if is_pm else " selected"}>AM</option>'
                f'<option value="PM"{" selected" if is_pm else ""}>PM</option>'
                f"</select>"
            )

        parts_html.append("</div>")

        return mark_safe(f'<div class="{class_str}">{"".join(parts_html)}</div>')


@register.tag("time_picker")
def do_time_picker(parser: Any, token: Any) -> template.Node:
    bits = token.split_contents()[1:]
    kwargs = _parse_kv_args(bits, parser)
    return TimePickerNode(kwargs)
