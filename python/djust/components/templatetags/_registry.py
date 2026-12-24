"""
Shared template-tag registry and helpers.

All templatetag sub-modules import ``register``, ``_resolve``, and
``_parse_kv_args`` from here so that every tag registers on the same
``template.Library`` instance.
"""

import re
import uuid  # noqa: F401 — re-exported for sub-modules
from typing import Any, Dict, List, Union

from django import template
from django.template.base import FilterExpression
from django.utils.html import conditional_escape  # noqa: F401
from django.utils.safestring import mark_safe  # noqa: F401

from djust.components.utils import CURRENCY_SYMBOLS  # noqa: F401
from djust.components.utils import interpolate_color  # noqa: F401
from djust.components.utils import safe_url  # noqa: F401

register = template.Library()

# Re-exports for sub-modules (see _charts.py, _forms.py, etc.)
__all__ = [
    "register",
    "uuid",
    "conditional_escape",
    "safe_url",
    "mark_safe",
    "CURRENCY_SYMBOLS",
    "interpolate_color",
    "_resolve",
    "_parse_kv_args",
]


def _resolve(value: Any, context: Dict[str, Any]) -> Any:
    """Resolve a template variable or return the literal value."""
    if isinstance(value, template.Variable):
        try:
            return value.resolve(context)
        except template.VariableDoesNotExist:
            return ""
    if isinstance(value, FilterExpression):
        return value.resolve(context)
    return value


#: A whole operand that is one quoted string, so ``"a"|default:"b"`` is not one.
_QUOTED = re.compile(r"""\A(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*')\Z""", re.S)


def _parse_kv_args(
    bits: List[str], parser: Any
) -> Dict[str, Union[str, template.Variable, FilterExpression]]:
    """Parse key=value arguments from template tag tokens.

    A value is a quoted string, a variable, or either with filters
    (``title=name|upper``), which Django compiles, so an unknown filter is a
    ``TemplateSyntaxError``.
    """
    kwargs: Dict[str, Union[str, template.Variable, FilterExpression]] = {}
    for bit in bits:
        if "=" in bit:
            key, val = bit.split("=", 1)
            if "|" in val and not _QUOTED.match(val):
                kwargs[key] = parser.compile_filter(val)
            # Strip quotes for literal strings
            elif (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                kwargs[key] = val[1:-1]
            else:
                kwargs[key] = template.Variable(val)
        else:
            raise template.TemplateSyntaxError(
                f"Unexpected argument '{bit}'. Use key=value format."
            )
    return kwargs
