"""Avatar component."""

import html
from djust import Component
from djust.components.utils import data_url_attr
from typing import Any


class Avatar(Component):
    """Avatar component with optional status indicator.

    Styled by ``djust_components/components.css``, which ``{% theme_head %}``
    links (#2993), on the active theme's tokens: a round ``--muted`` disc
    sized by ``dj-avatar-<size>``, with the status dot in the status colour.
    The classes it renders are ``dj-avatar``, ``dj-avatar-<size>``,
    ``dj-avatar-img``, ``dj-avatar-initials``, ``dj-avatar-status`` and
    ``dj-avatar-status-<status>``. ``--dj-avatar-size`` overrides the size;
    set it on the avatar element itself (the ``dj-avatar-<size>`` class sets
    it there, so a value inherited from a parent has no effect).

    Args:
        src: image URL
        alt: alt text
        initials: fallback initials
        size: xs, sm, md, lg, xl
        status: online, offline, busy, away"""

    def __init__(
        self,
        src: str = "",
        alt: str = "",
        initials: str = "",
        size: str = "md",
        status: str = "",
        custom_class: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            src=src,
            alt=alt,
            initials=initials,
            size=size,
            status=status,
            custom_class=custom_class,
            **kwargs,
        )
        self.src = src
        self.alt = alt
        self.initials = initials
        self.size = size
        self.status = status
        self.custom_class = custom_class

    def _render_custom(self) -> str:
        """Render the avatar HTML."""
        e_size = html.escape(self.size)
        cls = f"dj-avatar dj-avatar-{e_size}"
        if self.custom_class:
            cls += f" {html.escape(self.custom_class)}"
        if self.src:
            e_src = data_url_attr(self.src, image=True)
            e_alt = html.escape(str(self.alt))
            inner = f'<img class="dj-avatar-img" src="{e_src}" alt="{e_alt}">'
        else:
            initials = self.initials or (self.alt[:2].upper() if self.alt else "")
            inner = f'<span class="dj-avatar-initials">{html.escape(initials)}</span>'
        status_html = ""
        if self.status:
            e_status = html.escape(str(self.status))
            status_html = f'<span class="dj-avatar-status dj-avatar-status-{e_status}"></span>'
        return f'<div class="{cls}">{inner}{status_html}</div>'
