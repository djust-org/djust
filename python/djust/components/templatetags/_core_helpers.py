"""Part of ``djust.components.templatetags.djust_components``."""

from __future__ import annotations

from typing import Any
from django.utils.safestring import SafeString
from djust.components.templatetags._forms import _bound_field_value
from djust.components.templatetags._registry import _resolve
from django.utils.html import conditional_escape
import contextvars
import hashlib
from djust.components.templatetags._registry import register


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _item_attr(item: Any, name: str, default: Any = "") -> Any:
    """``getattr(item, name, default)`` that reads DATA: a callable attribute is not a value.

    A list item that is not a dict is read by attribute (``notif.title``). A ``str`` item has
    a ``title`` too, the METHOD ``str.title``, so ``{% notification_popover
    notifications=names %}`` rendered ``<built-in method title of str object at 0x...>`` into
    the page (#3667). A method is not what a caller meant by "the title of this item", so it
    reads as absent. (Django's own ``{{ item.title }}`` would CALL it; that is how a bare name
    would come out titlecased as the notification title, which is no more meant.)
    """
    value = getattr(item, name, default)
    return default if callable(value) else value


# ---------------------------------------------------------------------------
# 3. Accordion
# ---------------------------------------------------------------------------


def _handler_operands(kwargs: Any, context: Any) -> dict[str, Any]:
    """A tag's ``key=value`` arguments resolved and handed over as the Rust engine hands them to
    its native handler (``rust_handlers._python_operand``), for a node whose markup that handler
    draws (#4331)."""
    from djust.components.rust_handlers import _python_operand

    return {k: _python_operand(_resolve(v, context)) for k, v in kwargs.items()}


def _stable_id(prefix: str, *parts: Any) -> str:
    """An element id derived from a tag's arguments, the same on every render of the same call."""
    digest = hashlib.sha1(repr(parts).encode("utf-8"), usedforsecurity=False).hexdigest()
    return f"{prefix}-{digest[:6]}"


#: The current render's ``RenderContext`` for a tag function that has no ``context`` of its own
#: (``otp_input``, ``tag_input``): set by their template-tag wrappers around the call.
_ID_SCOPE: "contextvars.ContextVar[Any]" = contextvars.ContextVar(
    "djust_components_id_scope", default=None
)
_IDS_KEY = "djust_components.render_ids"


def _render_id(prefix: str, *parts: Any, context: Any = None) -> str:
    """A default element id that is stable across renders AND unique within one render.

    A LiveView re-renders every tag on every turn, so an id drawn at random (``uuid4``) or from a
    process-wide counter is a patch on every turn; an id derived from the arguments alone repeats
    when a page has two identical calls (two identical tooltips: duplicate ids, and
    ``aria-describedby`` / a label pointing at the wrong element). So: the arguments' digest,
    plus the call's occurrence among IDENTICAL calls in this render (the second gets ``-2``, the
    third ``-3``). The count lives in the render's own ``RenderContext`` (its base layer, which an
    ``{% include %}`` shares), so it restarts with every render and is never process-global; it is
    keyed on the arguments, so adding or removing a call changes only the ids of calls identical
    to it that come after it. Without a render context (the function called directly) the digest
    alone is returned.
    """
    base = _stable_id(prefix, *parts)
    render_context = getattr(context, "render_context", None) if context is not None else None
    if render_context is None:
        render_context = _ID_SCOPE.get()
    if render_context is None:
        return base
    seen = render_context.dicts[0].setdefault(_IDS_KEY, {})
    n = seen.get(base, 0) + 1
    seen[base] = n
    return base if n == 1 else f"{base}-{n}"


# ---------------------------------------------------------------------------
# 12. Avatar
# ---------------------------------------------------------------------------


@register.simple_tag
def avatar(
    src: Any = "", alt: Any = "", initials: Any = "", size: Any = "md", status: Any = ""
) -> str:
    """Render an avatar with optional status indicator.

    Args:
        src: image URL (if empty, shows initials)
        alt: alt text
        initials: fallback initials (e.g. "JD")
        size: xs, sm, md, lg, xl
        status: online, offline, busy, away, or empty
    """
    from djust.components.rust_handlers import render_avatar

    return render_avatar(src=src, alt=alt, initials=initials, size=size, status=status)


# ---------------------------------------------------------------------------
# 33. Combobox (searchable select with server-side filtering)
# ---------------------------------------------------------------------------


def _truthy_flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.lower() not in ("", "false", "0", "none")
    return bool(value)


def _from_bound_field(field: Any, values: dict) -> dict:
    """Fill unset ``name``/``label``/``value``/``error``/``helper``/``required``
    from a Django BoundField (anything else is ignored)."""
    if not hasattr(field, "html_name") or not hasattr(field, "field"):
        return values
    out = dict(values)
    if not out.get("name"):
        out["name"] = field.html_name
    if not out.get("label"):
        out["label"] = field.label or ""
    if not out.get("value"):
        current = _bound_field_value(field)
        out["value"] = "" if current is None else str(current)
    if not out.get("error") and field.errors:
        out["error"] = str(list(field.errors)[0])
    if not out.get("helper") and field.help_text:
        out["helper"] = str(field.help_text)
    if not out.get("required"):
        out["required"] = bool(getattr(field.field, "required", False))
    return out


def field_aria_attrs(
    id_prefix: str, error: Any = "", helper: Any = "", describedby: Any = "", invalid: Any = False
) -> str:
    """``aria-describedby`` / ``aria-invalid`` for a form control.

    The help text (``<id_prefix>-helper``) and the error (``<id_prefix>-error``)
    are described when present, followed by any ids in ``describedby``; an
    error, or ``invalid=True``, sets ``aria-invalid="true"``.
    """
    ids = []
    if helper:
        ids.append(f"{id_prefix}-helper")
    if error:
        ids.append(f"{id_prefix}-error")
    ids.extend(str(describedby or "").split())
    attrs = f' aria-describedby="{conditional_escape(" ".join(ids))}"' if ids else ""
    if error or _truthy_flag(invalid):
        attrs += ' aria-invalid="true"'
    return attrs


# ---------------------------------------------------------------------------
# Icon System (#178)
# ---------------------------------------------------------------------------


@register.simple_tag
def icon(name: Any = "", size: Any = "md", set: Any = "heroicons", **kwargs: Any) -> SafeString:
    """Render an SVG icon from a bundled icon set.

    Args:
        name: icon name (e.g. "check", "x-mark", "sun", "moon")
        size: xs (12px), sm (16px), md (20px), lg (24px)
        set: icon set name (default "heroicons"); extensible via
             DJUST_COMPONENTS_ICON_SETS setting
        **kwargs: extra HTML attributes — ``class`` adds CSS classes,
                  ``aria_label`` becomes ``aria-label``, etc.
    """
    from djust.components.icons import render_icon

    custom_class = kwargs.pop("custom_class", "")
    # Also accept 'class' as alias (but 'class' is a Python keyword,
    # so callers from Rust handlers can pass custom_class)
    return render_icon(
        name=name,
        size=size,
        icon_set=conditional_escape(set),
        custom_class=custom_class,
        **kwargs,
    )


def _plain_kwargs(kwargs: Any, context: Any) -> dict[str, Any]:
    """A tag's resolved arguments as the native handler reads them (#4331, D3): a ``mark_safe``
    string or a lazy string is the plain ``str`` it spells, so the one renderer escapes it, as it
    does on the Rust engine."""
    from djust.components.rust_handlers import _python_operand

    return {k: _python_operand(_resolve(v, context)) for k, v in kwargs.items()}
