"""Terminal component — monospace terminal emulator with ANSI color support."""

import html
import re
from typing import Any, Optional

from djust import Component
from djust.components.utils import style_attrs


class Terminal(Component):
    """Monospace terminal emulator display with ANSI color support.

    Renders terminal output lines with optional ANSI color code translation
    to CSS spans. Supports streaming via ``dj-hook``; the page must include
    ``djust_components/terminal.js``. With ``stream_event`` the hook appends the
    lines the view pushes (``self.push_event("term_out", {"lines": [...]})``)
    in the same ANSI styling (reset, bold, foreground colours; anything else
    stays visible as text, as it does for server-rendered lines), follows the
    newest line until the reader scrolls up, and honours ``show_line_numbers``
    and ``max_lines``. Set ``max_lines`` for a stream: without it every line
    stays in the page. The output is a ``role="log"`` region named by ``title``
    and kept ``aria-live="off"`` so a build log does not flood a screen reader.
    Stream the lines or re-render ``output``, not both for the same terminal.
    An app's own ``Terminal`` hook, in ``window.djust.hooks`` or
    ``window.DjustHooks``, replaces the shipped one (a hook assigned with
    ``window.DjustHooks = {...}`` after the script also drops it; merge with
    ``Object.assign`` instead).

    A line keeps at most 32 styles open at once and takes styles from the first
    16 parameters of a sequence; a style past either limit is dropped, and a
    reset (``0``) anywhere closes every open style.

    Usage in a LiveView::

        self.term = Terminal(
            output=["$ ls -la", "total 42", "drwxr-xr-x ..."],
            title="Build Output",
        )

    In template::

        {{ term|safe }}

    CSS Custom Properties::

        --dj-terminal-bg: background color
        --dj-terminal-fg: text color
        --dj-terminal-font-size: font size
        --dj-terminal-radius: border radius
        --dj-terminal-max-height: max height (scroll)

    Args:
        output: list of text lines to display
        title: optional title bar text
        stream_event: djust event for streaming new lines
        show_line_numbers: show line numbers (default False)
        wrap: wrap long lines (default False)
        custom_class: additional CSS classes
        max_lines: keep at most this many lines when streaming (0 = unlimited)
        auto_scroll: follow the newest line while streaming (default True; False
            leaves the scroll position alone; the follow also stops by itself
            when the reader scrolls up)
    """

    # Styles a line may have open at once, and SGR parameters in one sequence
    # that may open a style (terminal.js reads at most as many parameters).
    # Every open style is a nested span, so these bound how deep one line nests.
    MAX_OPEN_SPANS = 32
    MAX_PARAMS = 16

    ANSI_RE = re.compile(r"\033\[([0-9;]*)m")
    ANSI_COLORS = {
        "30": "#000",
        "31": "#e74c3c",
        "32": "#2ecc71",
        "33": "#f1c40f",
        "34": "#3498db",
        "35": "#9b59b6",
        "36": "#1abc9c",
        "37": "#ecf0f1",
        "90": "#7f8c8d",
        "91": "#ff6b6b",
        "92": "#55efc4",
        "93": "#ffeaa7",
        "94": "#74b9ff",
        "95": "#a29bfe",
        "96": "#81ecec",
        "97": "#fff",
    }

    def __init__(
        self,
        output: Optional[list] = None,
        title: str = "",
        stream_event: str = "",
        show_line_numbers: bool = False,
        wrap: bool = False,
        custom_class: str = "",
        max_lines: int = 0,
        auto_scroll: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            output=output,
            title=title,
            stream_event=stream_event,
            show_line_numbers=show_line_numbers,
            wrap=wrap,
            custom_class=custom_class,
            max_lines=max_lines,
            auto_scroll=auto_scroll,
            **kwargs,
        )
        self.output = output or []
        self.title = title
        self.stream_event = stream_event
        self.show_line_numbers = show_line_numbers
        self.wrap = wrap
        self.custom_class = custom_class
        self.max_lines = max_lines
        self.auto_scroll = auto_scroll

    @classmethod
    def _ansi_to_html(cls, text: str) -> str:
        """Convert ANSI escape codes to styled spans."""
        result = []
        open_spans = 0
        last_end = 0

        for m in cls.ANSI_RE.finditer(text):
            start, end = m.span()
            # Add text before this escape (escaped)
            before = html.escape(text[last_end:start])
            result.append(before)
            last_end = end

            codes = m.group(1).split(";")
            for index, code in enumerate(codes):
                if code == "0" or code == "":
                    # Reset
                    result.append("</span>" * open_spans)
                    open_spans = 0
                elif index >= cls.MAX_PARAMS or open_spans >= cls.MAX_OPEN_SPANS:
                    # A style past the caps is dropped, a reset anywhere is
                    # honoured (it closes every open span): an unbounded stack
                    # of nested spans is unbounded nesting in the page.
                    continue
                elif code == "1":
                    result.append(f"<span{style_attrs(font_weight='bold', css='font-weight:{}')}>")
                    open_spans += 1
                elif code in cls.ANSI_COLORS:
                    color = cls.ANSI_COLORS[code]
                    result.append(f"<span{style_attrs(color=color, css='color:{}')}>")
                    open_spans += 1

        # Remaining text
        result.append(html.escape(text[last_end:]))
        result.append("</span>" * open_spans)
        return "".join(result)

    def _render_custom(self) -> str:
        classes = ["dj-terminal"]
        if self.wrap:
            classes.append("dj-terminal--wrap")
        if self.custom_class:
            classes.append(html.escape(self.custom_class))
        class_str = " ".join(classes)

        title_html = ""
        if self.title:
            e_title = html.escape(str(self.title))
            title_html = (
                f'<div class="dj-terminal__titlebar">'
                f'<span class="dj-terminal__title">{e_title}</span>'
                f'<span class="dj-terminal__dots">'
                f'<span class="dj-terminal__dot dj-terminal__dot--red"></span>'
                f'<span class="dj-terminal__dot dj-terminal__dot--yellow"></span>'
                f'<span class="dj-terminal__dot dj-terminal__dot--green"></span>'
                f"</span></div>"
            )

        lines_html = []
        for i, line in enumerate(self.output):
            line_text = self._ansi_to_html(str(line))
            num_html = ""
            if self.show_line_numbers:
                num_html = f'<span class="dj-terminal__line-num">{i + 1}</span>'
            lines_html.append(
                f'<div class="dj-terminal__line">{num_html}'
                f'<span class="dj-terminal__text">{line_text}</span></div>'
            )

        stream_attr = ""
        if self.stream_event:
            e_stream = html.escape(self.stream_event)
            stream_attr = f' data-stream-event="{e_stream}"'

        # What the Terminal hook needs to render and trim streamed lines like these.
        hook_attrs = ""
        if self.show_line_numbers:
            hook_attrs += ' data-line-numbers="true"'
        try:
            max_lines = int(self.max_lines)
        except (ValueError, TypeError):
            max_lines = 0
        if max_lines > 0:
            hook_attrs += f' data-max-lines="{max_lines}"'
        if not self.auto_scroll:
            hook_attrs += ' data-auto-scroll="false"'

        return (
            f'<div class="{class_str}" dj-hook="Terminal"{stream_attr}{hook_attrs}>'
            f"{title_html}"
            f'<div class="dj-terminal__body">{"".join(lines_html)}</div>'
            f"</div>"
        )
