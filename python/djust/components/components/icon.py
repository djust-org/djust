"""Icon component."""

import html
from djust import Component
from djust.components.icons import render_icon
from typing import Any


class Icon(Component):
    """Icon component wrapper.

    Args:
        name: icon name
        size: xs, sm, md, lg
        icon_set: icon set name (default heroicons)"""

    def __init__(
        self,
        name: str = "",
        size: str = "md",
        icon_set: str = "heroicons",
        custom_class: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            name=name,
            size=size,
            icon_set=icon_set,
            custom_class=custom_class,
            **kwargs,
        )
        self.name = name
        self.size = size
        self.icon_set = icon_set
        self.custom_class = custom_class

    def _render_custom(self) -> str:
        """The SVG of ``name``, or a placeholder element for a name the set does not have."""
        svg = render_icon(self.name, self.size, self.icon_set, self.custom_class)
        if svg:
            return svg
        e_name = html.escape(self.name)
        e_size = html.escape(self.size)
        e_set = html.escape(self.icon_set)
        cls = f"dj-icon dj-icon--{e_size}"
        if self.custom_class:
            cls += f" {html.escape(self.custom_class)}"
        return (
            f'<span class="{cls}" data-icon="{e_name}" data-set="{e_set}" '
            f'aria-hidden="true"></span>'
        )
