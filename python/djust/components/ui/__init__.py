"""
UI components drawn with the project's CSS framework (``css_framework``).

Two kinds:

- Stateless classes for form fields and page structure: ``Input``, ``Select``,
  ``Checkbox``, ``Table``, ``NavBar`` and so on.
- Stateful ``*Component`` classes with event handlers of their own:
  ``AlertComponent``, ``ModalComponent`` and so on.

``Alert``, ``Badge``, ``Button``, ``Card`` and the other names shared with
``djust.components.components`` exist only there.
"""

from typing import Any

# Stateless components (high-performance, display-only)
from .button_group_simple import ButtonGroup
from .checkbox_simple import Checkbox
from .divider_simple import Divider
from .input_simple import Input
from .list_group_simple import ListGroup
from .navbar_simple import NavBar
from .offcanvas_simple import Offcanvas
from .radio_simple import Radio
from .range_simple import Range
from .select_simple import Select
from .table_simple import Table
from .textarea_simple import TextArea

# Stateful components (interactive, with lifecycle)
from .alert import AlertComponent
from .badge import BadgeComponent
from .button import ButtonComponent
from .card import CardComponent
from .dropdown import DropdownComponent, DropdownItem
from .modal import ModalComponent
from .progress import ProgressComponent
from .spinner import SpinnerComponent

__all__ = [
    # Simple stateless components
    "ButtonGroup",
    "Checkbox",
    "Divider",
    "Input",
    "ListGroup",
    "NavBar",
    "Offcanvas",
    "Radio",
    "Range",
    "Select",
    "Table",
    "TextArea",
    # Interactive stateful components
    "AlertComponent",
    "BadgeComponent",
    "ButtonComponent",
    "CardComponent",
    "DropdownComponent",
    "DropdownItem",
    "ModalComponent",
    "ProgressComponent",
    "SpinnerComponent",
]


def __getattr__(name: str) -> Any:  # PEP 562
    """Name the replacement for a class djust 2.0 removed."""
    from ..._removed_settings import refuse_removed_name

    refuse_removed_name(__name__, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
