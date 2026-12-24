"""
Shared utilities for djust-components.

Centralises functions and constants that were previously duplicated across
templatetags, rust_handlers, mixins, and component classes.
"""

import datetime
import logging
import math
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from django.utils import timezone
from django.utils.functional import Promise
from django.utils.html import conditional_escape, escape
from django.utils.safestring import SafeData

from djust.security.urls import url_as_parsed, url_is_protocol_relative

logger = logging.getLogger(__name__)

__all__ = [
    "CURRENCY_SYMBOLS",
    "STYLES_META",
    "format_cell",
    "interpolate_color",
    "interpolate_color_gradient",
    "safe_css_color",
    "safe_css_length",
    "safe_css_number",
    "safe_css_ratio",
    "progress_fill",
    "safe_url",
    "row_pointer_style",
    "strict_styles",
    "style_attrs",
    "style_value",
    "table_column",
    "table_row",
    "table_rows",
    "table_value_is_url",
    "unique_ids",
    "url_allowed",
    "url_as_parsed",
    "url_attr",
    "url_is_protocol_relative",
]


# ---------------------------------------------------------------------------
# Currency symbols
# ---------------------------------------------------------------------------

CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "EUR": "\u20ac",
    "GBP": "\u00a3",
    "JPY": "\u00a5",
    "CAD": "CA$",
    "AUD": "A$",
    "CHF": "CHF",
    "CNY": "\u00a5",
    "INR": "\u20b9",
    "BRL": "R$",
    "KRW": "\u20a9",
    "MXN": "MX$",
}


# ---------------------------------------------------------------------------
# Cell formatting
# ---------------------------------------------------------------------------


def iso_day(value: Any) -> Any:
    """A ``date`` or ``datetime`` as ``YYYY-MM-DD`` (an aware one in the current time zone);
    any other value unchanged."""
    if isinstance(value, datetime.datetime):
        return (timezone.localtime(value) if timezone.is_aware(value) else value).strftime(
            "%Y-%m-%d"
        )
    if isinstance(value, datetime.date):
        return value.strftime("%Y-%m-%d")
    return value


def format_cell(value: Any, col: Any) -> str:
    """Format a cell value based on column type declaration.

    Supported types: number, currency, date, percentage, boolean.

    Args:
        value: The raw cell value.
        col: Column definition dict (or non-dict, in which case the value is
             simply stringified).

    Returns:
        Formatted string.
    """
    if not isinstance(col, dict):
        return str(value) if value is not None else ""
    col_type = col.get("type", "")
    if not col_type or value is None or value == "":
        return str(value) if value is not None else ""

    if col_type == "number":
        try:
            num = float(value)
            decimals = col.get("decimals", 0)
            if decimals > 0:
                return f"{num:,.{decimals}f}"
            if num == int(num):
                return f"{int(num):,}"
            return f"{num:,.2f}"
        except (ValueError, TypeError):
            return str(value)
    elif col_type == "currency":
        try:
            num = float(value)
            symbol = col.get("currency_symbol", "$")
            decimals = col.get("decimals", 2)
            return f"{symbol}{num:,.{decimals}f}"
        except (ValueError, TypeError):
            return str(value)
    elif col_type == "percentage":
        try:
            num = float(value)
            decimals = col.get("decimals", 1)
            return f"{num:.{decimals}f}%"
        except (ValueError, TypeError):
            return str(value)
    elif col_type == "boolean":
        truthy = str(value).lower() in ("true", "1", "yes")
        true_label = col.get("true_label", "Yes")
        false_label = col.get("false_label", "No")
        return str(true_label if truthy else false_label)
    elif col_type == "date":
        fmt = col.get("date_format", "")
        if fmt and hasattr(value, "strftime"):
            try:
                return str(value.strftime(fmt))
            except (ValueError, AttributeError):
                return str(value)
        return str(value)
    return str(value)


# ---------------------------------------------------------------------------
# Color interpolation
# ---------------------------------------------------------------------------


def interpolate_color(c1: str, c2: str, t: float) -> str:
    """Linearly interpolate between two hex colors.

    Args:
        c1: Start hex color (e.g. ``"#f0f9ff"``).
        c2: End hex color.
        t: Interpolation factor 0.0 .. 1.0.

    Returns:
        Interpolated hex color string.
    """

    def parse_hex(c: str) -> tuple[int, int, int]:
        c = c.lstrip("#")
        if len(c) == 3:
            c = c[0] * 2 + c[1] * 2 + c[2] * 2
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)

    r1, g1, b1 = parse_hex(c1)
    r2, g2, b2 = parse_hex(c2)
    r = int(r1 + (r2 - r1) * t)
    g = int(g1 + (g2 - g1) * t)
    b = int(b1 + (b2 - b1) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def interpolate_color_gradient(colors: list[str], ratio: float) -> str:
    """Interpolate across a multi-stop color gradient.

    Args:
        colors: List of hex color strings (at least 1).
        ratio: Position in the gradient, 0.0 .. 1.0.

    Returns:
        Interpolated hex color string.
    """
    if len(colors) < 2:
        return colors[0] if colors else "#000000"

    if len(colors) == 2:
        idx = 0
        local_ratio = ratio
    else:
        segments = len(colors) - 1
        segment = min(int(ratio * segments), segments - 1)
        idx = segment
        local_ratio = (ratio * segments) - segment

    c1 = colors[idx]
    c2 = colors[idx + 1] if idx + 1 < len(colors) else colors[idx]
    return interpolate_color(c1, c2, local_ratio)


# ---------------------------------------------------------------------------
# CSS values written into a style attribute
# ---------------------------------------------------------------------------
#
# HTML escaping keeps a value inside its attribute, but not inside its CSS
# declaration: a value such as ``red;position:fixed`` would add declarations.
# The helpers below accept only the value shapes a component documents and
# return ``default`` for anything else. A value that is accepted is returned
# unchanged, so callers keep escaping it as before.

_CSS_NAMED_COLORS = frozenset(
    """
    aliceblue antiquewhite aqua aquamarine azure beige bisque black
    blanchedalmond blue blueviolet brown burlywood cadetblue chartreuse
    chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan
    darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta
    darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen
    darkslateblue darkslategray darkslategrey darkturquoise darkviolet
    deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite
    forestgreen fuchsia gainsboro ghostwhite gold goldenrod gray green
    greenyellow grey honeydew hotpink indianred indigo ivory khaki lavender
    lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
    lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon
    lightseagreen lightskyblue lightslategray lightslategrey lightsteelblue
    lightyellow lime limegreen linen magenta maroon mediumaquamarine
    mediumblue mediumorchid mediumpurple mediumseagreen mediumslateblue
    mediumspringgreen mediumturquoise mediumvioletred midnightblue mintcream
    mistyrose moccasin navajowhite navy oldlace olive olivedrab orange
    orangered orchid palegoldenrod palegreen paleturquoise palevioletred
    papayawhip peachpuff peru pink plum powderblue purple rebeccapurple red
    rosybrown royalblue saddlebrown salmon sandybrown seagreen seashell
    sienna silver skyblue slateblue slategray slategrey snow springgreen
    steelblue tan teal thistle tomato turquoise violet wheat white
    whitesmoke yellow yellowgreen transparent currentcolor
    """.split()
)

_CSS_MAX_VALUE_LEN = 200
_CSS_NUM = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
# A custom property reference such as ``var(--primary)`` (no fallback).
_CSS_VAR = r"var\(\s*--[A-Za-z0-9_-]+\s*\)"
_CSS_COLOR_ARG = rf"(?:{_CSS_NUM}(?:%|deg|grad|rad|turn)?|none|{_CSS_VAR})"
_CSS_COLOR_SEP = r"(?:\s*[,/]\s*|\s+)"
_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_COLOR_FUNC_RE = re.compile(
    rf"(?:rgba?|hsla?)\(\s*{_CSS_COLOR_ARG}(?:{_CSS_COLOR_SEP}{_CSS_COLOR_ARG}){{0,3}}\s*\)",
    re.IGNORECASE,
)
_CSS_VAR_RE = re.compile(_CSS_VAR)


def _exact_str(value: Any) -> str:
    """``value`` as the EXACT ``str`` type, with the content ``str(value)`` has.

    The URL and CSS checks below read the text with ``strip()``, ``lower()``, slices and the like.
    On a ``str`` subclass those methods are the subclass's, and one may hand back a marked-safe
    (or otherwise special) object, so a check that ran on its result could be skipped by the
    value's own type. ``"".join`` builds a new base ``str`` from the content alone, and every
    later operation is then the base type's.
    """
    text = str(value)
    return text if type(text) is str else "".join((text,))


def safe_css_color(value: Any, default: str = "") -> str:
    """Return ``value`` if it is a plain CSS colour, else ``default``.

    Accepted: ``#rgb``, ``#rgba``, ``#rrggbb``, ``#rrggbbaa``; a CSS named
    colour (including ``transparent`` and ``currentcolor``, any case);
    ``rgb()``/``rgba()``/``hsl()``/``hsla()`` whose arguments are plain
    numbers, percentages, angles or ``var(--name)`` references; and a bare
    ``var(--name)`` reference (the theme palette, e.g. ``hsl(var(--primary))``).
    Surrounding whitespace is allowed. Anything else returns ``default``.
    """
    if value is None:
        return default
    text = _exact_str(value)
    candidate = text.strip()
    if not candidate or len(candidate) > _CSS_MAX_VALUE_LEN:
        return default
    if (
        _HEX_COLOR_RE.fullmatch(candidate)
        or candidate.lower() in _CSS_NAMED_COLORS
        or _COLOR_FUNC_RE.fullmatch(candidate)
        or _CSS_VAR_RE.fullmatch(candidate)
    ):
        return text
    return default


_CSS_LENGTH_KEYWORDS = frozenset(
    {
        "auto",
        "none",
        "inherit",
        "initial",
        "unset",
        "revert",
        "fit-content",
        "min-content",
        "max-content",
    }
)
_CSS_LENGTH_CHARS_RE = re.compile(r"[A-Za-z0-9.%+\-*/ ,()_]+")
_CSS_LENGTH_UNITS = (
    "cqmin|cqmax|vmin|vmax|cqw|cqh|cqi|cqb|svh|svw|lvh|lvw|dvh|dvw|rem|rlh|"
    "px|em|ex|ch|vw|vh|vi|vb|cm|mm|in|pt|pc|fr|lh|q"
)
_CSS_LENGTH_NUM_RE = re.compile(
    rf"{_CSS_NUM}(?:%|(?:{_CSS_LENGTH_UNITS})(?![A-Za-z0-9_]))?", re.IGNORECASE
)
_CSS_LENGTH_FUNC_RE = re.compile(r"(?:calc|min|max|clamp)\(", re.IGNORECASE)
_CSS_LENGTH_REST_RE = re.compile(r"[0\s+\-*/,()]*")


def safe_css_length(value: Any, default: str = "") -> str:
    """Return ``value`` if it is a plain CSS length, else ``default``.

    Accepted: numbers with an optional length unit or ``%`` (one value or
    several separated by spaces, as ``gap`` takes); the keywords ``auto``,
    ``none``, ``inherit``, ``initial``, ``unset``, ``revert``, ``fit-content``,
    ``min-content`` and ``max-content``; ``var(--name)`` references; and
    ``calc()``, ``min()``, ``max()`` and ``clamp()`` built from those.
    Anything else (another function, a quote, ``;``, ``:``, a backslash,
    a comment) returns ``default``.
    """
    if value is None:
        return default
    text = _exact_str(value)
    candidate = text.strip()
    if not candidate or len(candidate) > _CSS_MAX_VALUE_LEN:
        return default
    if candidate.lower() in _CSS_LENGTH_KEYWORDS:
        return text
    if not _CSS_LENGTH_CHARS_RE.fullmatch(candidate) or "/*" in candidate or "*/" in candidate:
        return default
    rest = _CSS_VAR_RE.sub("0", candidate)
    rest = _CSS_LENGTH_NUM_RE.sub("0", rest)
    rest = _CSS_LENGTH_FUNC_RE.sub("(", rest)
    if not _CSS_LENGTH_REST_RE.fullmatch(rest):
        return default
    depth = 0
    for ch in rest:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return default
    return text if depth == 0 else default


_CSS_RATIO_RE = re.compile(
    rf"(?:auto\s+)?{_CSS_NUM}(?:\s*/\s*{_CSS_NUM})?(?:\s+auto)?|auto", re.IGNORECASE
)


def safe_css_ratio(value: Any, default: str = "") -> str:
    """Return ``value`` if it is a CSS ``aspect-ratio`` (``16/9``, ``1.5``,
    ``auto``, ``auto 4/3``), else ``default``."""
    if value is None:
        return default
    text = _exact_str(value)
    candidate = text.strip()
    if candidate and len(candidate) <= _CSS_MAX_VALUE_LEN and _CSS_RATIO_RE.fullmatch(candidate):
        return text
    return default


_CSS_NUMBER_RE = re.compile(_CSS_NUM)
_CSS_INTEGER_RE = re.compile(r"[+-]?\d+")


def safe_css_number(value: Any, default: str = "", *, integer: bool = False) -> str:
    """Return ``value`` (as text) if it is a plain number, else ``default``.

    With ``integer=True`` only whole numbers (and ``auto``, as ``z-index``
    takes) are accepted."""
    if value is None or isinstance(value, bool):
        return default
    text = _exact_str(value)
    candidate = text.strip()
    if len(candidate) > _CSS_MAX_VALUE_LEN:
        return default
    if integer:
        ok = bool(_CSS_INTEGER_RE.fullmatch(candidate)) or candidate.lower() == "auto"
    else:
        ok = bool(_CSS_NUMBER_RE.fullmatch(candidate))
    return text if ok else default


# ---------------------------------------------------------------------------
# Free-form style values under a strict CSP (#3979)
# ---------------------------------------------------------------------------
#
# A component that must set a value no class can stand for (a column width, a colour, an
# item height) writes it through ``style_attrs``. The value is validated HERE, by the kind of
# the property; a value that fails is dropped. By default it is an inline ``style``. A
# ``style-src`` without 'unsafe-inline' refuses every ``style="..."`` attribute, so with
# ``DJUST_CONFIG["csp_strict"]`` on it is ``data-dj-style-<property>="<value>"``
# instead, and the client module ``54-dj-style.js`` applies it with
# ``element.style.setProperty`` (the CSSOM, which a strict CSP allows).

_STYLE_ATTR_PREFIX = "data-dj-style-"
_CSS_TIME_RE = re.compile(rf"{_CSS_NUM}(?:ms|s)", re.IGNORECASE)
_CSS_GRID_LINE_RE = re.compile(r"\d{1,4}(?:\s*/\s*span\s+\d{1,4})?|span\s+\d{1,4}|auto")


def _style_keyword(*words: str) -> Any:
    allowed = frozenset(words)

    def check(value: Any) -> str:
        text = _exact_str(value).strip()
        return text if text.lower() in allowed else ""

    return check


def _style_length(value: Any) -> str:
    return safe_css_length(value, "").strip()


def _style_color(value: Any) -> str:
    return safe_css_color(value, "").strip()


def _style_integer(value: Any) -> str:
    return safe_css_number(value, "", integer=True).strip()


def _style_number(value: Any) -> str:
    return safe_css_number(value, "").strip()


def _style_ratio(value: Any) -> str:
    return safe_css_ratio(value, "").strip()


def _style_time(value: Any) -> str:
    text = _exact_str(value).strip()
    return text if _CSS_TIME_RE.fullmatch(text) else ""


def _style_grid_line(value: Any) -> str:
    text = _exact_str(value).strip()
    return text if _CSS_GRID_LINE_RE.fullmatch(text) else ""


def _split_top(text: str, sep: str) -> list[str]:
    """``text`` split at each ``sep`` outside parentheses (``sep=" "``: any whitespace)."""
    parts, depth, cur = [], 0, ""
    for ch in text:
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and (ch.isspace() if sep == " " else ch == sep):
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return [p.strip() for p in parts + [cur] if p.strip()]


def _style_track(text: str) -> bool:
    """One grid track: what :func:`safe_css_length` accepts, or ``minmax(<that>, <that>)``."""
    if text.lower().startswith("minmax(") and text.endswith(")"):
        args = _split_top(text[7:-1], ",")
        return len(args) == 2 and all(_style_track(a) for a in args)
    return bool(safe_css_length(text, ""))


def _style_grid_tracks(value: Any) -> str:
    """``repeat(<n>, <track>)``, or tracks separated by spaces (``grid-template-columns``,
    ``grid-auto-rows``)."""
    text = _exact_str(value).strip()
    if not text or len(text) > _CSS_MAX_VALUE_LEN:
        return ""
    if text.lower().startswith("repeat(") and text.endswith(")"):
        args = _split_top(text[7:-1], ",")
        ok = len(args) == 2 and args[0].isdigit() and _style_track(args[1])
        return text if ok else ""
    tracks = _split_top(text, " ")
    return text if tracks and all(_style_track(t) for t in tracks) else ""


def _style_z_index(value: Any) -> str:
    """An integer stacking order within +/-9999 (nothing can be lifted above everything)."""
    text = safe_css_number(value, "", integer=True).strip()
    return text if text and text.lower() != "auto" and abs(int(text)) <= 9999 else ""


#: Every CSS property ``style_attrs`` writes, in one list: the client's own copy
#: (``54-dj-style.js``) is pinned equal to it, both ways, by
#: ``python/djust/tests/test_csp_free_form_styles_3979.py`` and ``tests/js/dj_style.test.js``.
STYLE_PROPERTY_NAMES = (
    "width",
    "min-width",
    "max-width",
    "height",
    "min-height",
    "max-height",
    "top",
    "left",
    "margin-right",
    "padding-left",
    "gap",
    "font-size",
    "--dj-masonry-gap",
    "background-color",
    "color",
    "border-top-color",
    "--dj-calendar-event-color",
    "--dj-collab-sel-color",
    "z-index",
    "-webkit-line-clamp",
    "--dj-masonry-columns",
    "--dj-data-card-grid-cols",
    "flex",
    "aspect-ratio",
    "animation-delay",
    "grid-column",
    "grid-row",
    "grid-template-columns",
    "grid-auto-rows",
    "position",
    "display",
    "overflow",
    "overflow-y",
    "-webkit-box-orient",
    "font-weight",
)

_STYLE_KINDS: dict[str, Any] = {
    "background-color": _style_color,
    "color": _style_color,
    "border-top-color": _style_color,
    "--dj-calendar-event-color": _style_color,
    "--dj-collab-sel-color": _style_color,
    "z-index": _style_z_index,
    "-webkit-line-clamp": _style_integer,
    "--dj-masonry-columns": _style_integer,
    "--dj-data-card-grid-cols": _style_integer,
    "flex": _style_number,
    "aspect-ratio": _style_ratio,
    "animation-delay": _style_time,
    "grid-column": _style_grid_line,
    "grid-row": _style_grid_line,
    "grid-template-columns": _style_grid_tracks,
    "grid-auto-rows": _style_grid_tracks,
    # Only what the call sites use: never ``fixed`` / ``absolute`` (an element that covers
    # the page).
    "position": _style_keyword("sticky", "relative"),
    "display": _style_keyword("grid", "-webkit-box"),
    "overflow": _style_keyword("auto", "hidden", "scroll", "visible", "clip"),
    "overflow-y": _style_keyword("auto", "hidden", "scroll", "visible", "clip"),
    "-webkit-box-orient": _style_keyword("vertical", "horizontal"),
    "font-weight": _style_keyword("bold", "normal"),
}

#: The check each property's value passes (a length unless listed in ``_STYLE_KINDS``).
STYLE_PROPERTIES: dict[str, Any] = {
    name: _STYLE_KINDS.get(name, _style_length) for name in STYLE_PROPERTY_NAMES
}

_STYLE_WARNED: set[str] = set()

#: The page-level marker of strict-CSP style mode, written into the head of a LiveView page
#: (and by ``{% djust_client_config %}``). ``54-dj-style.js`` applies nothing without it, so
#: ``data-dj-style-*`` on a page that did not opt in stays inert (#3979).
STYLES_META = '<meta name="djust-styles" content="attrs">'


def csp_strict() -> bool:
    """Whether djust writes its output for a strict Content-Security-Policy (#3979, #4146).

    ``DJUST_CONFIG["csp_strict"]``, off by default. The one switch :func:`style_attrs`
    (and the Rust components' ``strict_styles`` argument, a wire name kept), the constant styles
    of #4139 and the inline handlers of #4146 follow.
    """
    from djust.config import config

    return bool(config.get("csp_strict", False))


#: The name :func:`csp_strict` had while it covered styles only (#3979).
strict_styles = csp_strict


def style_attrs(props: Any = None, /, *, css: str | None = None, **kwargs: Any) -> str:
    """Free-form style values as attributes, in the mode the project chose (#3979).

    ``style_attrs({"min-width": w})`` or ``style_attrs(width=w, min_height=h)`` (an underscore
    in a keyword is a hyphen). Each value is first checked by its property's kind
    (:data:`STYLE_PROPERTIES`): a length (:func:`safe_css_length`: a number with a unit or
    ``%``, a keyword, ``var()``, ``calc()`` ...), a colour (:func:`safe_css_color`), an integer, a
    ratio, a time, a grid line or track list, or a keyword from a fixed set. ``None`` and ``""``
    write nothing. A value that fails is dropped, never written, with one warning per property.
    A marked-safe value is judged as the plain text it prints. A property outside the table is a
    programming error and raises ``ValueError``.

    The values that pass are then written

    * by default, as an inline ``style`` attribute: ``' style="width:240px"'``. ``css`` is the
      declaration text with one ``{}`` per property in order (a site keeps its exact markup:
      ``css="height: {};"``); without it, ``prop:value`` pairs joined by ``;``. When a value
      was dropped the pairs are written instead.
    * with ``DJUST_CONFIG["csp_strict"]`` on (a ``style-src`` without
      'unsafe-inline'), as ``' data-dj-style data-dj-style-width="240px"'``, which the client
      module ``54-dj-style.js`` applies with ``element.style.setProperty`` (the CSSOM, which a
      strict CSP allows). The bare ``data-dj-style`` marks the element for the client.

    Returns ``""`` when nothing passes. The text has a leading space, ready to follow a tag name
    or another attribute.
    """
    items: list[tuple[str, Any]] = list(dict(props or {}).items())
    items += [(key.replace("_", "-"), value) for key, value in kwargs.items()]
    pairs = [(prop, style_value(prop, value)) for prop, value in items]
    kept = [(prop, text) for prop, text in pairs if text]
    if not kept:
        return ""
    if csp_strict():
        return " data-dj-style" + "".join(
            f' {_STYLE_ATTR_PREFIX}{prop}="{escape(text)}"' for prop, text in kept
        )
    if css is not None and len(kept) == len(pairs):
        declarations = css.format(*(text for _, text in kept))
    else:
        declarations = ";".join(f"{prop}:{text}" for prop, text in kept)
    return f' style="{escape(declarations)}"'


#: A clickable data-table row's pointer cursor (#4139). By default the inline style it has always
#: carried: the ``data-table-row-clickable`` rule lives only in ``components.css``, which a page
#: may not load. Under ``DJUST_CONFIG["csp_strict"]`` (a strict CSP refuses the inline
#: style) nothing, and the class carries it.
_ROW_POINTER_STYLE = ' style="cursor:pointer"'


def row_pointer_style() -> str:
    """The clickable row's inline pointer cursor by default, ``""`` in strict mode (#4139)."""
    return "" if csp_strict() else _ROW_POINTER_STYLE


def progress_fill(percent: Any, *, css: str = "width: {}%") -> tuple[str, str]:
    """``(class, style)`` for a percent fill (a progress bar), in both modes (#3979).

    The class is ``dj-progress-w-N`` (``N`` the whole percent, clamped to 0..100), defined in
    the components stylesheets: no JavaScript and no first-paint jump. By default the style is
    also the inline width the bar has always carried (``css`` with the percent as written), so a
    page without those stylesheets draws it as before; with
    ``DJUST_CONFIG["csp_strict"]`` on there is no style, only the class.
    """
    try:
        number = float(percent)
    except (TypeError, ValueError):
        number = 0.0
    finite = math.isfinite(number)
    clamped = max(0.0, min(100.0, number)) if finite else 0.0
    # Half up, as the Rust components round (``f64::round``): one bar, one class.
    whole = int(clamped + 0.5)
    if csp_strict():
        return f"dj-progress-w-{whole}", ""
    # A number already in range is written as given (the bar's old markup); anything else
    # (out of range, not a number, text) as the clamped number.
    if type(percent) in (int, float) and finite and number == clamped:
        shown = str(percent)
    else:
        shown = f"{clamped:g}"
    return f"dj-progress-w-{whole}", f' style="{escape(css.format(shown))}"'


def style_value(prop: str, value: Any) -> str:
    """The check :func:`style_attrs` makes, for one property: ``value`` as the plain text to
    write, or ``""`` (nothing to write).

    For a caller that needs the checked value itself (a template that writes the attribute,
    a fallback default: ``style_value("height", h) or "400px"``). ``None`` and ``""`` return
    ``""``; a value that fails is dropped with one warning per property; a property outside
    :data:`STYLE_PROPERTIES` raises ``ValueError``.
    """
    check = STYLE_PROPERTIES.get(prop)
    if check is None:
        raise ValueError(f"style_attrs: {prop!r} is not in STYLE_PROPERTIES")
    if value is None or isinstance(value, bool) or _exact_str(value).strip() == "":
        return ""
    text: str = check(value)
    if not text and prop not in _STYLE_WARNED:
        _STYLE_WARNED.add(prop)
        logger.warning(
            "Dropped a %s value that is not a plain CSS value (#3979); "
            "further invalid %s values are dropped silently",
            prop,
            prop,
        )
    return text


# ---------------------------------------------------------------------------
# URL attributes
# ---------------------------------------------------------------------------

# Schemes allowed in an href/action navigation context. Anything else
# (javascript:, vbscript:, data:, …) is replaced with "#".
_SAFE_URL_SCHEMES = frozenset({"http", "https", "mailto", "tel", "ftp", "ftps"})

# Browsers ignore leading/embedded ASCII control chars + whitespace when
# resolving a URL scheme, so a value such as "java\tscript:" / "java\nscript:"
# / "java\x00script:" still reads as that scheme. Strip them ALL before the
# scheme probe so the evasions collapse to the canonical form.
_CTRL_WS_RE = re.compile(r"[\x00-\x20]+")


def safe_url(value: Any) -> str:
    """Escape a URL for an HTML attribute AND neutralize dangerous schemes.

    HTML-escaping (``conditional_escape``) prevents attribute breakout but does
    NOT stop a ``javascript:`` URI (which needs no escapable characters) — so a
    built-in component rendering a user-supplied URL into ``href``/``action``
    must validate the scheme too. Use this at every
    navigation-context URL sink in the component tags; it is NOT for ``<img src>``
    (where ``javascript:`` doesn't execute and ``data:`` images are legitimate).

    Policy:
      * Relative / anchor / query / scheme-less URLs (``/x``, ``#frag``, ``?q=1``)
        → allowed (HTML-escaped).
      * Absolute URL whose scheme is in :data:`_SAFE_URL_SCHEMES` → allowed.
      * Any other scheme (``javascript:``/``vbscript:``/``data:``/…), including
        control-char/whitespace-obfuscated variants, and any value that fails to
        parse → replaced with ``"#"`` (fail-closed).
    """
    s = _exact_str(value).strip()
    if not s:
        return ""
    if not url_allowed(s):
        return "#"
    escaped: str = conditional_escape(s)
    return escaped


def url_allowed(value: Any, *, image: bool = False) -> bool:
    """Whether ``value`` may be printed into an ``href``/``action``/``src``.

    This is the allowlist decision :func:`safe_url` makes, without the escaping or
    the ``"#"`` substitution, so a caller that must keep the original value (a
    template that escapes it once itself) applies the SAME rule instead of writing a
    second one. ``djust_theming`` is that caller (#3677).

    ``True`` for an empty value, a relative / anchor / query / scheme-less URL and an
    absolute URL whose scheme is in :data:`_SAFE_URL_SCHEMES`. ``False`` for any other
    scheme (``javascript:``, ``livescript:``, ``blob:``, ``file:``, custom schemes, ...)
    including case-folded and control-character-obfuscated forms, and for a value that
    fails to parse. With ``image=True`` an inline ``data:image/...`` URI is also
    allowed, for ``<img src>``. A marked-safe (``SafeData``) value is judged like any
    other string.

    This is a SCHEME allowlist, not an origin check: a URL to another host is allowed, as it is
    in an ``<a href>``. A slot that must stay on this site (a root-relative asset path, a
    same-origin redirect) says so with :func:`url_is_protocol_relative`.

    This only JUDGES the scheme. A caller that prints the value must also escape it:
    ``safe_url`` does, and ``djust_theming`` hands its templates plain text (a
    ``SafeData`` URL is converted first), because a template prints a ``SafeData``
    raw and ``mark_safe("&#x6A;avascript:x")`` passes this check (it has no scheme
    until a browser decodes the reference).
    """
    s = _exact_str(value).strip()
    if not s:
        return True
    if image and _is_data_image(s):
        return True
    try:
        scheme = urlsplit(s).scheme.lower()
    except ValueError:
        return False
    if scheme and scheme not in _SAFE_URL_SCHEMES:
        return False
    # Belt-and-suspenders: catch parser-evasion where the obfuscated value has
    # an empty/odd urlsplit scheme but a browser would still see a bad scheme.
    probe = _CTRL_WS_RE.sub("", s).lower()
    return not probe.startswith(("javascript:", "vbscript:", "data:"))


# Image sources may legitimately be inline ``data:image/...`` URIs.
_DATA_IMAGE_RE = re.compile(r"^data:image/[a-z0-9.+-]+[;,]")


def _is_data_image(value: Any) -> bool:
    """Whether ``value`` is an inline ``data:image/...`` URI (control chars ignored)."""
    return bool(_DATA_IMAGE_RE.match(_CTRL_WS_RE.sub("", _exact_str(value)).lower()))


def unique_ids(items: Any) -> bool:
    """Whether a sortable list's items can all be keyed by their ``id``.

    The VDOM diff keys children on ``data-key``; it falls back to positional
    diffing, and warns (DJE-050/051), when siblings repeat a key or only some
    carry one. So the key is emitted only when every dict item has a distinct,
    non-empty ``id``.
    """
    if not isinstance(items, list):
        return False
    ids = [str(item.get("id", "")) for item in items if isinstance(item, dict)]
    return bool(ids) and all(ids) and len(set(ids)) == len(ids)


#: The two no-op hrefs a dropdown toggle or a JavaScript-driven link uses. Exact text (after
#: ``strip`` and case-folding, nothing appended), in an ``href`` only: neither runs script. Every
#: other ``javascript:`` URL is neutralised, marked safe or not (#3898).
_NOOP_HREFS = frozenset({"javascript:void(0)", "javascript:;"})


def url_attr(value: Any, *, image: bool = False, honor_safe: bool = True) -> str:
    """Return ``value`` ready to place inside a quoted ``href``/``src``/``action``.

    The value is HTML-escaped (:func:`safe_url`), and a URL whose scheme is not a navigation
    scheme (``javascript:``, ``vbscript:``, ``data:``, ...) becomes ``"#"``. With ``image=True`` an
    inline ``data:image/...`` URI is also accepted (escaped), for ``<img src>``.

    A value marked safe (``mark_safe`` / ``SafeString`` / a lazy one / anything with ``__html__``)
    is NOT exempt (#3898): the marker means "no HTML escaping needed" in a text slot, not
    "navigable". The one exception is the literal no-op ``href`` ``javascript:void(0)`` /
    ``javascript:;`` (:data:`_NOOP_HREFS`), accepted marked or not, never for an image.

    ``honor_safe`` is kept for a caller that must return a marked-safe value untouched; no
    call site in the package passes ``True`` or leaves the default (pinned by
    ``python/djust/tests/test_marked_safe_attribute_sweep_3898.py``): pass ``honor_safe=False``
    or use :func:`data_url_attr`.
    """
    if value is None:
        return ""
    text = _exact_str(value)  # the base type: every check below is the base type's own
    if not image and text.strip().lower() in _NOOP_HREFS:
        return text.strip().lower()
    if honor_safe and isinstance(value, SafeData):
        return text
    if image and _is_data_image(text):
        escaped: str = conditional_escape(text.strip())
        return escaped
    return safe_url(value)


def data_url_attr(value: Any, *, image: bool = False) -> str:
    """:func:`url_attr` for every URL a component prints: read out of an item dict, a list of
    images, a row, a constructor argument or a template tag's own keyword (#3898, #3894).

    A marked-safe value (``mark_safe``, a lazy one, ``Markup``) is checked and escaped like any
    other, except the literal no-op hrefs of :data:`_NOOP_HREFS`. ``mark_safe`` keeps markup in a
    TEXT slot; it does not mean "use this as a URL".
    ``python/djust/tests/test_marked_safe_attribute_sweep_3898.py`` pins that no call site uses
    :func:`url_attr`'s ``honor_safe`` default.
    """
    return url_attr(value, image=image, honor_safe=False)


def attr_text(value: Any) -> str:
    """``value`` escaped for a quoted attribute, whatever it is marked as (#3898).

    ``conditional_escape`` leaves a marked-safe value (and anything with ``__html__``) as it is,
    which is right in a text slot and lets the value out of an attribute. This always escapes
    (``django.utils.html.escape``), so it is for ``class=``, ``id=``, ``data-*`` and the like.
    """
    return str(escape(_exact_str(value)))


def calendar_month(year: Any, month: Any, today: Any = None) -> "tuple[int, int]":
    """The ``(year, month)`` a ``{% date_picker %}`` shows, each defaulted on its own (#4134).

    A year that is not a whole number from 1 to 9999 is this year; a month that is
    not one from 1 to 12 is this month. So ``year=2030`` with no month shows this
    month of 2030, and ``0`` (or nothing) shows today's. A boolean is neither.
    Shared by the tag and ``djust.components.descriptors.DatePicker`` so the month
    the calendar shows is the month previous / next step from.
    """
    import datetime

    today = today or datetime.date.today()

    def whole(value: Any, low: int, high: int) -> "int | None":
        if isinstance(value, bool) or value is None or value == "":
            return None
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if low <= number <= high else None

    y = whole(year, datetime.MINYEAR, datetime.MAXYEAR)
    m = whole(month, 1, 12)
    return (today.year if y is None else y, today.month if m is None else m)


def event_is_off(value: Any) -> bool:
    """Whether a tag's event argument turns its control off (#4134).

    ``None``, ``False`` and ``""`` all mean "no control": a tag whose control is
    optional (a close or dismiss button) leaves it out, so nothing sends an event
    no handler answers. Any other value is an event name. One rule for all three
    because each of them, drawn as ``dj-click``, sends a name nothing answers.
    """
    return value is None or value is False or value == ""


def component_id_attr(component_id: Any) -> str:
    """`` data-component-id="..."`` for a control whose event a declared component
    answers, or ``""`` when no ``component_id=`` was given (#4134).

    The client sends the nearest ``data-component-id`` with the event, so with two
    components of one type on a view (``confirm = Modal()``, ``delete = Modal()``)
    the event reaches the one the tag names. Put it on those controls only, never
    on an element that also holds controls sending the application's own events.
    """
    if event_is_off(component_id):
        return ""
    return f' data-component-id="{attr_text(component_id)}"'


#: The HTML spec's "ASCII whitespace": TAB, LF, FF, CR and SPACE. Not VT, and not
#: Unicode whitespace (``str.isspace()`` would be both): a browser does not split
#: a ``srcset`` on U+00A0, so neither may this.
_ASCII_WS = "\t\n\f\r "


def _srcset_candidates(text: str) -> list[tuple[str, list[str]]]:
    """``[(url, descriptors)]`` of an ``srcset`` value: the HTML spec's "parse a
    srcset attribute", step for step
    (https://html.spec.whatwg.org/multipage/images.html#parse-a-srcset-attribute).

    A candidate's URL is the run of non-whitespace characters after any commas and
    whitespace; if it ends in commas they are removed and it has no descriptors.
    Otherwise descriptors are tokenised by the spec's three states, and
    PARENTHESES DO NOT NEST: the first ``)`` after a ``(`` ends the "in parens"
    state (``((),`` is one descriptor ``(()`` followed by a comma). A browser may
    later drop a candidate whose descriptors are invalid; that is not modelled:
    every candidate's URL is returned, because a URL that survives to the browser
    through a candidate this parser skipped is exactly the bypass to avoid.
    """
    out: list[tuple[str, list[str]]] = []
    pos, n = 0, len(text)
    while True:
        while pos < n and (text[pos] in _ASCII_WS or text[pos] == ","):
            pos += 1
        if pos >= n:
            return out
        start = pos
        while pos < n and text[pos] not in _ASCII_WS:
            pos += 1
        url = text[start:pos]
        descriptors: list[str] = []
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            while pos < n and text[pos] in _ASCII_WS:
                pos += 1
            current, state = "", "descriptor"
            while True:
                c = text[pos] if pos < n else None
                if state == "descriptor":
                    if c is None:
                        if current:
                            descriptors.append(current)
                        break
                    if c in _ASCII_WS:
                        if current:
                            descriptors.append(current)
                        current, state = "", "after"
                    elif c == ",":
                        pos += 1
                        if current:
                            descriptors.append(current)
                        break
                    elif c == "(":
                        current, state = current + c, "parens"
                    else:
                        current += c
                elif state == "parens":
                    if c is None:
                        descriptors.append(current)
                        break
                    current += c
                    if c == ")":
                        state = "descriptor"
                else:  # after a descriptor
                    if c is None:
                        break
                    if c not in _ASCII_WS:
                        state = "descriptor"
                        pos -= 1
                pos += 1
        out.append((url, descriptors))


def srcset_attr(value: Any, *, honor_safe: bool = True) -> str:
    """Return ``value`` ready to place inside a quoted ``srcset``.

    Each candidate's URL (split as :func:`_srcset_candidates` does) goes through
    :func:`url_attr` as an image source (a script scheme becomes ``"#"``,
    ``data:image/...`` stays) and its descriptors (``2x``, ``480w``) are
    HTML-escaped. Values the developer marked safe are returned unchanged, as
    :func:`url_attr` does, unless ``honor_safe=False``. A value with no candidate
    gives ``""`` (so a caller can omit the attribute).
    """
    if value is None:
        return ""
    if honor_safe and isinstance(value, SafeData):
        return str(value)
    parts = []
    for url, descriptors in _srcset_candidates(_exact_str(value)):
        candidate = url_attr(url, image=True, honor_safe=False)
        if not candidate:
            continue
        if descriptors:
            candidate += " " + " ".join(str(conditional_escape(d)) for d in descriptors)
        parts.append(candidate)
    return ", ".join(parts)


def rich_html(value: Any) -> str:
    """HTML for a slot whose content is itself HTML, such as an editor's value.

    Values marked safe pass through unchanged. Anything else is cleaned to
    the Markdown component's tag and attribute allowlist, so stored rich text
    keeps its formatting while scripts, event-handler attributes and
    non-http(s)/mailto URLs are removed.
    """
    if value is None:
        return ""
    if isinstance(value, SafeData):
        return str(value)
    from .components.markdown import _sanitize

    return _sanitize(str(value))


# ---------------------------------------------------------------------------
# data_table rows and columns, as both engines read them (#3895)
# ---------------------------------------------------------------------------

#: Every attribute either ``data_table`` implementation reads off a column: ``table.html`` reads
#: ``key``, ``label``, ``sortable``, ``width``, ``link`` and ``link_class``; the native handler
#: also reads the rest (and ``format_cell`` the type options). A column given as an object or a
#: namedtuple is read through these names into the dict form.
TABLE_COLUMN_ATTRS: tuple[str, ...] = (
    "key",
    "label",
    "sortable",
    "filterable",
    "filter_type",
    "filter_options",
    "width",
    "pinned",
    "link",
    "link_class",
    "type",
    "cell_class",
    "cell_template",
    "stats",
    "decimals",
    "currency_symbol",
    "true_label",
    "false_label",
    "date_format",
)

#: ``(column key, attribute)`` pairs already warned about, so a table re-rendered on every event
#: logs a callable once per process, not once per render.
_WARNED_CALLABLE_COLUMNS: set[tuple[str, str]] = set()


def _warn_callable_column(column: Any, names: list[str]) -> None:
    key = _exact_str(column)
    for name in names:
        if (key, name) in _WARNED_CALLABLE_COLUMNS:
            continue
        _WARNED_CALLABLE_COLUMNS.add((key, name))
        logger.warning(
            "data_table column %r: %r is a function, which a column cannot hold; it is ignored, "
            "as if the column had no %r. Compute the value into the row instead.",
            key,
            name,
            name,
        )


def _column_fields(col: Any) -> Any:
    """``col``'s fields as a mapping when it is a namedtuple (a real one, or the native handler's
    ``NamedTupleValue``, which is a list), else ``None``."""
    fields = getattr(col, "_fields", None)
    if isinstance(col, (list, tuple)) and isinstance(fields, tuple) and len(fields) == len(col):
        return dict(zip(fields, col))
    return None


def table_column(col: Any) -> Any:
    """A ``data_table`` column as both engines read it (#3895).

    * A dict is returned as it is, except that a value which is a function is dropped (a warning
      names the column once): Django would call it while reading ``col.link``, the native handler
      could only ever be handed its text, so neither does anything with it. A link that is
      computed belongs in the row.
    * A namedtuple or any other object (not a scalar, not a list) becomes the dict of the
      :data:`TABLE_COLUMN_ATTRS` it has, read as ``table.html`` reads ``col.key``, so the native
      handler, which is handed the column after a JSON round trip, draws what the Python tag draws.
      A function there is dropped the same way.
    * Anything else (a bare name, a number, ``None``, a list) is returned unchanged: the bare-name
      rule decides it.
    """
    if isinstance(col, dict):
        dropped = [name for name, value in col.items() if callable(value)]
        if not dropped:
            return col
        _warn_callable_column(col.get("key", ""), [str(name) for name in dropped])
        return {name: value for name, value in col.items() if name not in dropped}
    fields = _column_fields(col)
    if fields is None and (
        col is None
        or isinstance(col, (str, bytes, int, float, list, tuple, set, frozenset, Promise))
    ):
        return col
    out: dict[str, Any] = {}
    dropped = []
    for name in TABLE_COLUMN_ATTRS:
        if fields is not None:
            if name not in fields:
                continue
            value = fields[name]
        else:
            try:
                value = getattr(col, name)
            except AttributeError:
                continue
        if callable(value):
            dropped.append(name)
            continue
        out[name] = value
    if dropped:
        _warn_callable_column(out.get("key", ""), dropped)
    return out


def _row_attribute(row: Any, name: str) -> Any:
    """``row.<name>`` of a plain object, as a template reads it, or ``_MISSING``.

    A name starting with ``_`` is never read (Django's rule). A method is called with no argument,
    unless it is marked ``alters_data`` or ``do_not_call_in_templates`` (then nothing is read), and
    a call that needs an argument reads nothing.
    """
    if not name or name.startswith("_"):
        return _MISSING
    try:
        value = getattr(row, name)
    except AttributeError:
        return _MISSING
    if callable(value):
        if getattr(value, "alters_data", False) or getattr(
            value, "do_not_call_in_templates", False
        ):
            return _MISSING
        try:
            value = value()
        except TypeError:
            return _MISSING
    return value


_MISSING = object()


def table_row(row: Any, keys: Any) -> Any:
    """A ``data_table`` row as the mapping both engines read (#3895).

    * A mapping is returned as it is.
    * A model instance is the dict the serializer makes of it, the one the native handler is
      handed (``normalize_django_value``): the exposure floor applies, so a field that is
      excluded (``password``, ``djust_exclude_fields``, a field outside
      ``djust_serializable_fields``) is not in it and its cell is empty on both engines. A floor
      proxy (what the engine hands a native handler for a model) is read through its own hook.
    * Any other object is the dict of the ``keys`` it has as attributes (:func:`_row_attribute`).
    * A scalar, a list or ``None`` is returned unchanged: not a row (the Python tag draws an empty
      row, the native handler omits it).
    """
    if isinstance(row, Mapping):
        return row
    if row is None or isinstance(row, (str, bytes, int, float, list, tuple, set, frozenset)):
        return row
    from django.db import models

    if isinstance(row, models.Model):
        from djust.serialization import normalize_django_value

        floored = normalize_django_value(row)
        return floored if isinstance(floored, Mapping) else {}
    hook = getattr(row, "__djust_serialize__", None)
    if callable(hook):
        floored = hook()
        if isinstance(floored, Mapping):
            return floored
    out = {}
    for key in keys:
        if not isinstance(key, str) or key in out:
            continue
        value = _row_attribute(row, key)
        if value is not _MISSING:
            out[key] = value
    return out


def table_rows(rows: Any, keys: Any) -> Any:
    """``rows`` with each row as :func:`table_row` reads it; ``rows`` itself (the same object)
    when every row is already a mapping, so a table of dicts is untouched."""
    if isinstance(rows, (list, tuple)) and all(isinstance(row, Mapping) for row in rows):
        return rows
    try:
        items = list(rows)
    except TypeError:
        return rows
    key_list = [key for key in keys if isinstance(key, str)]
    return [table_row(row, key_list) for row in items]


def table_value_is_url(value: Any) -> bool:
    """Whether a row's value can be a URL at all (#3895): not ``None``, not blank text, and not a
    number that is not one (``NaN``, an infinity), whose text ``nan`` would be a relative link."""
    if value is None:
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return str(value).strip() != ""
