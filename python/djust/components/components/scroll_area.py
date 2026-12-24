"""ScrollArea component."""

import html
from django.utils.html import conditional_escape
from djust import Component
from typing import Any
from djust.components.utils import safe_css_length
from djust.components.utils import style_attrs


class ScrollArea(Component):
    """Scrollable area container component.

    Args:
        content: scrollable content (pre-rendered HTML)
        max_height: CSS max-height value
        label: accessible label"""

    def __init__(
        self,
        content: str = "",
        max_height: str = "400px",
        label: str = "Scrollable content",
        custom_class: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            content=content,
            max_height=max_height,
            label=label,
            custom_class=custom_class,
            **kwargs,
        )
        self.content = content
        self.max_height = max_height
        self.label = label
        self.custom_class = custom_class

    def _render_custom(self) -> str:
        """Render the scrollarea HTML."""
        cls = "dj-scroll-area"
        if self.custom_class:
            cls += f" {html.escape(self.custom_class)}"
        e_label = html.escape(str(self.label))
        e_max = html.escape(safe_css_length(self.max_height, "400px"))
        return (
            f'<div class="{cls}" role="region" aria-label="{e_label}"'
            f"{style_attrs(max_height=e_max, overflow_y='auto', css='max-height: {}; overflow-y: {};')}>"
            f"{conditional_escape(self.content)}</div>"
        )
