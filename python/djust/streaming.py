"""
Streaming support for LiveView — real-time partial DOM updates.

Enables token-by-token streaming (e.g., LLM chat responses) by sending
incremental DOM updates over WebSocket without full re-renders.

Usage:
    class ChatView(LiveView):
        template_name = 'chat.html'

        async def mount(self, request, **kwargs):
            self.messages = []

        @event_handler
        async def send_message(self, content: Any, **kwargs):
            self.messages.append({"role": "user", "content": content})
            self.messages.append({"role": "assistant", "content": ""})

            async for token in llm_stream(content):
                self.messages[-1]["content"] += token
                await self.stream_to("messages", target="#message-list")
"""

import asyncio
import logging
import re
import time
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TYPE_CHECKING

logger = logging.getLogger(__name__)

# Minimum interval between stream updates (~60fps)
MIN_STREAM_INTERVAL_S = 1.0 / 60  # ~16ms


def _overwrites_target(op: dict) -> bool:
    """True if ``op`` replaces its target's whole content on the client."""
    return op["op"] == "replace" or (op["op"] == "text" and op.get("mode") == "replace")


def _queue_stream_op(queued: Optional[List[dict]], op: dict) -> List[dict]:
    """Add ``op`` to a stream's queued ops so the client ends in the same state.

    A queued op used to be replaced by the next one ("only latest matters"),
    which is right for a replace and drops text for an append: five appends
    inside one rate window reached the client as the first and the last.

    - An op that overwrites its target (``replace``, ``text`` in replace mode)
      makes every queued op for that target moot, so they are dropped.
    - A text append or prepend is merged into the target's last queued text
      op when the result is one op: append onto an append or a replace,
      prepend onto a prepend or a replace. Otherwise it is queued after it.

    Ops for different targets don't affect each other, so only the target's
    own last op matters; the queue stays one or two ops per target.
    """
    ops = list(queued or ())
    target = op["target"]
    if _overwrites_target(op):
        return [q for q in ops if q["target"] != target] + [op]
    if op["op"] == "text":
        mode = op.get("mode")
        for i in range(len(ops) - 1, -1, -1):
            last = ops[i]
            if last["target"] != target:
                continue
            if last["op"] == "text":
                last_mode = last.get("mode")
                if mode == "append" and last_mode in ("append", "replace"):
                    ops[i] = dict(last, text=last["text"] + op["text"])
                    return ops
                if mode == "prepend" and last_mode in ("prepend", "replace"):
                    ops[i] = dict(last, text=op["text"] + last["text"])
                    return ops
            break
    ops.append(op)
    return ops


_VOID_ELEMENTS = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)


class _ElementFinder(HTMLParser):
    """Finds the content of the first element with a given attribute value.

    Counts nested elements of the same name, so the content ends at the element's
    own closing tag and not at the first one inside it.
    """

    def __init__(self, html: str, name: str, value: str) -> None:
        super().__init__(convert_charrefs=True)
        self._html = html
        self._wanted = (name.lower(), value)
        self._line_starts = [0, *(m.end() for m in re.finditer("\n", html))]
        self._tag: Optional[str] = None
        self._depth = 0
        self._start = 0
        self._end: Optional[int] = None

    def inner_html(self) -> Optional[str]:
        self.feed(self._html)
        self.close()
        if self._tag is None:
            return None
        return self._html[self._start : self._end]

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._line_starts[line - 1] + column

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if self._tag is None:
            if self._wanted in attrs:
                self._tag = tag
                self._start = self._offset() + len(self.get_starttag_text() or "")
                self._depth = 1
                if tag in _VOID_ELEMENTS:
                    self._end = self._start
        elif self._end is None and tag == self._tag:
            self._depth += 1

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        # ``<div/>`` opens a div in HTML: the slash means nothing there.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self._end is None and tag == self._tag:
            self._depth -= 1
            if self._depth == 0:
                self._end = self._offset()


class StreamingMixin:
    """
    Mixin that provides streaming capabilities for LiveView.

    Requires the view to have a `_ws_consumer` reference set by the WebSocket
    consumer during mount. This allows the view to send messages directly
    during async handler execution (not just after handler returns).
    """

    if TYPE_CHECKING:
        # Cooperating attributes/methods supplied by the host class (LiveView).
        # Declared type-only so the strict-island mypy run resolves them on the
        # mixin without a runtime change — the real definitions live on LiveView
        # (template_name/template at live_view.py:291-292; get_context_data on
        # mixins/context.py). This mixin is never instantiated standalone.
        template_name: Optional[str]
        template: Optional[str]

        def get_context_data(self, **kwargs: Any) -> Dict[str, Any]: ...

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._ws_consumer = None  # Set by LiveViewConsumer
        self._stream_batch: Dict[str, List[dict]] = {}  # Pending ops by stream name
        self._last_stream_time: float = 0.0
        self._stream_flush_task: Optional[asyncio.Task] = None
        self._stream_flush_sending: bool = False  # the flush task is sending its batch

    async def stream_to(
        self,
        stream_name: str,
        target: Optional[str] = None,
        html: Optional[str] = None,
    ) -> None:
        """
        Send a streaming partial update to the client.

        If `html` is provided, sends it directly. Otherwise, re-renders only
        the target element from the current template context.

        This batches rapid updates to ~60fps max.

        Args:
            stream_name: Logical name for the stream (e.g., "messages")
            target: CSS selector for the container to update (e.g., "#message-list")
            html: Optional pre-rendered HTML fragment to send directly
        """
        if self._stream_send_target() is None:
            logger.warning("stream_to() called but no live transport (WebSocket or SSE) attached")
            return

        now = time.monotonic()
        elapsed = now - self._last_stream_time

        # Build the operation
        op = {
            "op": "replace",
            "target": target or f"[dj-stream='{stream_name}']",
        }

        if html is not None:
            # Developer-supplied HTML is sent as given (#2999): it may rely on
            # whitespace (`white-space: pre-wrap` chat output), and it is not
            # server-VDOM content either way — see _normalize_stream_html.
            op["html"] = html
        else:
            # Re-render the target fragment from current state
            op["html"] = self._normalize_stream_html(
                await self._render_stream_fragment(stream_name, target)
            )

        # Batch or send immediately
        await self._send_or_queue_stream_op(stream_name, op, now, elapsed)

    async def astream_insert(
        self,
        stream_name: str,
        html: str,
        at: str = "append",
        target: Optional[str] = None,
    ) -> None:
        """
        Insert HTML into a stream container, sent now (not with the next render).

        Named ``astream_insert`` (2.0) so it does not collide with the sync
        collection-stream ``StreamsMixin.stream_insert``, which comes first in
        ``LiveView``'s bases and used to shadow it.

        Args:
            stream_name: Logical name for the stream
            html: HTML fragment to insert
            at: "append" or "prepend"
            target: CSS selector (defaults to [dj-stream='name'])
        """
        if self._stream_send_target() is None:
            return

        op = {
            "op": at,  # "append" or "prepend"
            "target": target or f"[dj-stream='{stream_name}']",
            "html": html,
        }
        await self._send_stream_ops(stream_name, [op])

    async def stream_text(
        self,
        stream_name: str,
        text: str,
        mode: str = "append",
        target: Optional[str] = None,
    ) -> None:
        """
        Stream text content to a target element.

        Args:
            stream_name: Logical name for the stream
            text: Text content to stream
            mode: "append", "replace", or "prepend"
            target: CSS selector (defaults to [dj-stream='name'])
        """
        if self._stream_send_target() is None:
            return

        op = {
            "op": "text",
            "target": target or f"[dj-stream='{stream_name}']",
            "text": text,
            "mode": mode,
        }

        now = time.monotonic()
        elapsed = now - self._last_stream_time
        await self._send_or_queue_stream_op(stream_name, op, now, elapsed)

    async def stream_error(
        self,
        stream_name: str,
        error: str,
        target: Optional[str] = None,
    ) -> None:
        """
        Send an error state to a stream target, preserving partial content.

        Args:
            stream_name: Logical name for the stream
            error: Error message to display
            target: CSS selector (defaults to [dj-stream='name'])
        """
        if self._stream_send_target() is None:
            return

        op = {
            "op": "error",
            "target": target or f"[dj-stream='{stream_name}']",
            "error": error,
        }
        await self._send_terminal_stream_op(stream_name, op)

    async def stream_start(
        self,
        stream_name: str,
        target: Optional[str] = None,
    ) -> None:
        """
        Signal the start of a stream to the client.

        Args:
            stream_name: Logical name for the stream
            target: CSS selector (defaults to [dj-stream='name'])
        """
        if self._stream_send_target() is None:
            return

        op = {
            "op": "start",
            "target": target or f"[dj-stream='{stream_name}']",
        }
        await self._send_stream_ops(stream_name, [op])

    async def stream_done(
        self,
        stream_name: str,
        target: Optional[str] = None,
    ) -> None:
        """
        Signal the end of a stream to the client.

        Args:
            stream_name: Logical name for the stream
            target: CSS selector (defaults to [dj-stream='name'])
        """
        if self._stream_send_target() is None:
            return

        op = {
            "op": "done",
            "target": target or f"[dj-stream='{stream_name}']",
        }
        await self._send_terminal_stream_op(stream_name, op)

    async def astream_delete(
        self,
        stream_name: str,
        selector: str,
    ) -> None:
        """
        Remove an element from the DOM, sent now. ``astream_delete`` for the
        same reason as :meth:`astream_insert`.

        Args:
            stream_name: Logical name for the stream
            selector: CSS selector of element to remove
        """
        if self._stream_send_target() is None:
            return

        op = {
            "op": "delete",
            "target": selector,
        }
        await self._send_stream_ops(stream_name, [op])

    async def push_state(self) -> None:
        """
        Send current state to the client immediately (full re-render).

        Useful for long-running async operations that want to show
        intermediate state (e.g., "Analyzing..." → "Done").

        Works over the WebSocket and SSE transports (#4256). On the HTTP
        fallback there is no live channel: it logs a warning and returns.
        """
        from djust._internal.transport.live_target import sse_runtime_for

        consumer = self.__dict__.get("_ws_consumer")
        sse_runtime = None if consumer is not None else sse_runtime_for(self)
        if consumer is None and sse_runtime is None:
            logger.warning("push_state() called but no live transport (WebSocket or SSE) attached")
            return

        from asgiref.sync import sync_to_async
        import json

        # Re-render the full view. Over the WebSocket the Rust ``version`` is
        # DISCARDED for the wire — this path bypasses ``_send_update`` and sends
        # frames directly, but it is a client-CHECKED send path (the client
        # writes ``clientVdomVersion = data.version`` at
        # 02-response-handler.ts:77), so both frames MUST stamp the
        # consumer-owned monotonic counter (#1788, HIDDEN #2). Over SSE the
        # client is calibrated to the Rust counter (#1858), so the transport's
        # ``next_client_version`` returns the Rust version (#4256).
        # ADR-036: the rendered tree's public contracts travel with the frame
        # (captured in the same operation); a strict client invalidates its
        # scope on a DOM frame without them. Discovery failure withholds it.
        from djust._internal.render.background_render import direct_render_contract_fields

        send: Callable[[Dict[str, Any]], Awaitable[None]]
        if consumer is not None:
            runtime = getattr(consumer, "_runtime", None)
            send = consumer.send_json

            def next_version(_html: str, _rust_version: int) -> int:
                return consumer._next_version()  # type: ignore[no-any-return]

        else:
            runtime = sse_runtime
            transport = sse_runtime.transport
            send = transport.send
            next_version = transport.next_client_version

        def render() -> Any:
            rendered = self.render_with_diff()
            return rendered, direct_render_contract_fields(self, runtime)

        (html, patches, _version), contract_fields = await sync_to_async(render)()
        if contract_fields is None:
            logger.warning("push_state() withheld: render parameter contracts unavailable")
            return
        snapshot = contract_fields.get("parameter_contract_snapshot") or {}
        # The SSE transport stamps from the pre-strip html; the version is taken
        # at send time so WS keeps its counter order (#4256).
        rendered_html = html

        from djust._internal.render.render_frame import drain_effects, render_frame

        if patches is not None:
            patch_list = json.loads(patches) if patches else []
            dom: Dict[str, Any] = {"patches": patch_list}
        else:
            html = await sync_to_async(self._strip_comments_and_whitespace)(html)
            html = await sync_to_async(self._extract_liveview_content)(html)
            dom = {"html": html}
        # One frame (#3658): the render and the push events queued so far
        # (only those, as before: the turn end sends the rest).
        await send(
            render_frame(
                effects=drain_effects(self, kinds=("push_event",)),
                source="push_state",
                **dom,
                version=next_version(rendered_html, _version),
                **snapshot,
            )
        )

    def _normalize_stream_html(self, html: str) -> str:
        """Normalize a re-rendered stream fragment like the LiveView template (#2999).

        ``stream_to()`` without ``html`` re-renders the view's template with
        Django and sends the target's innerHTML, which the client sets with
        ``innerHTML``. The page itself is rendered from the NORMALIZED template
        (``_strip_comments_and_whitespace``), so the fragment gets the same
        pass: otherwise an un-normalized ``{% for %}<div>…</div> {% endfor %}``
        would put a ``" "`` between two blocks — a node the client counts as a
        child (it counts text that is exactly ``" "``) and the page never had.
        The fragment is wrapped in an element while normalizing so whitespace
        at its edges is treated as the container's first/last child, as the
        parser would.

        Developer-supplied stream HTML (``stream_to(html=…)``,
        ``stream_insert``) is sent untouched: it may depend on its whitespace,
        and stream content is not server-VDOM content either way (it carries
        no dj-ids; the server's tree never saw it), so a container that
        receives it must not also be patched by the server — mark it
        ``dj-update="ignore"``. A " " inside such a container shifts nothing
        outside it: child indices are per parent.
        """
        strip = getattr(self, "_strip_comments_and_whitespace", None)
        if not html or strip is None:
            return html
        wrapped = strip(f"<div>{html}</div>")
        if wrapped.startswith("<div>") and wrapped.endswith("</div>"):
            return wrapped[len("<div>") : -len("</div>")]
        return html

    async def _render_stream_fragment(self, stream_name: str, target: Optional[str] = None) -> str:
        """
        Render a fragment of the template for the stream target.

        For simplicity, re-renders the full template and extracts the target element.
        A future optimization could use partial template rendering.
        """
        from asgiref.sync import sync_to_async
        from django.template.loader import render_to_string

        from djust._internal.render.include_guard import include_guard_scope
        from .sync_turn import sync_step

        context = await sync_to_async(sync_step(self, "render", self.get_context_data))()

        if self.template_name:
            # The scope is a ContextVar and asgiref runs the thread with a copy of this task's
            # context, so entering it here guards the render on the worker thread (#3880).
            with include_guard_scope():
                html = await sync_to_async(render_to_string)(self.template_name, context)
        elif self.template:
            from django.template import Template, Context

            tmpl = Template(self.template)
            with include_guard_scope():
                html = await sync_to_async(tmpl.render)(Context(context))
        else:
            return ""

        # Extract the target element's innerHTML
        selector = target or f"[dj-stream='{stream_name}']"
        return self._extract_element_html(html, selector)

    @staticmethod
    def _extract_element_html(html: str, selector: str) -> str:
        """
        The innerHTML of the element *selector* matches in *html*.

        Understands ``#id`` and ``[attr='value']``. For another selector, or when
        nothing matches, returns *html* unchanged.
        """
        if selector.startswith("#"):
            name, value = "id", selector[1:]
        else:
            attr_match = re.fullmatch(r"\[([\w:-]+)=['\"]?([^'\"]+)['\"]?\]", selector.strip())
            if attr_match is None:
                return html
            name, value = attr_match.groups()
        finder = _ElementFinder(html, name, value)
        inner = finder.inner_html()
        return html if inner is None else inner

    def _stream_send_target(self) -> Optional[Callable[[Dict[str, Any]], Awaitable[None]]]:
        """The sink stream frames go to, or ``None`` (#4232).

        WebSocket first (``_ws_consumer.send_json``); else the SSE session's
        runtime transport, but only while that session still serves this view
        (a view replaced by ``live_redirect`` keeps ``_sse_session`` and must not
        write into the new page's queue). The SSE path goes through the runtime
        transport, so a slot's session stamps ``target_id`` like the WS slot.
        The HTTP fallback has neither: stream ops are a no-op there.
        """
        from djust._internal.transport.live_target import sse_runtime_for

        consumer = self.__dict__.get("_ws_consumer")
        if consumer is not None:
            return consumer.send_json  # type: ignore[no-any-return]
        runtime = sse_runtime_for(self)
        if runtime is None:
            return None
        return runtime.transport.send  # type: ignore[no-any-return]

    async def _send_stream_ops(self, stream_name: str, ops: List[dict]) -> None:
        """Send stream operations over the live transport (WebSocket or SSE)."""
        send = self._stream_send_target()
        if send is None:
            return

        await send(
            {
                "type": "stream",
                "stream": stream_name,
                "ops": ops,
            }
        )

    async def _send_or_queue_stream_op(
        self, stream_name: str, op: dict, now: float, elapsed: float
    ) -> None:
        """Send ``op`` now if the rate window has passed, otherwise queue it.

        Ops of one stream reach the client in the order they were made
        (#3227). The window can pass while an older op of the stream is still
        queued: the flush's deadline has come but it has not run yet (the
        coroutine did synchronous work without yielding), or it is still
        sending a batch it already took. So an immediate send first sends the
        stream's queued ops, and while the flush is sending the new op is
        queued instead; the flush schedules a successor for it. Queued ops
        are merged by ``_queue_stream_op``: a replace supersedes the target's
        queued ops, text appends and prepends accumulate.
        """
        if elapsed >= MIN_STREAM_INTERVAL_S and not getattr(self, "_stream_flush_sending", False):
            queued = self._stream_batch.pop(stream_name, None) or []
            await self._send_stream_ops(stream_name, queued + [op])
            self._last_stream_time = now
            return
        self._stream_batch[stream_name] = _queue_stream_op(self._stream_batch.get(stream_name), op)
        if not self._stream_flush_task or self._stream_flush_task.done():
            delay = max(MIN_STREAM_INTERVAL_S - elapsed, 0.0)
            self._stream_flush_task = asyncio.ensure_future(self._flush_stream_batch(delay))

    async def _flush_stream_batch(self, delay: float) -> None:
        """Flush batched stream operations after a delay.

        The batch is taken as a whole before the first send, so an op queued
        while a send is awaited lands in a fresh batch (flushed by the next
        task) instead of mutating the dict being iterated. The flag marks the
        send phase for ``_send_terminal_stream_op`` (#3227).
        """
        await asyncio.sleep(delay)

        batch = self._stream_batch
        self._stream_batch = {}
        self._stream_flush_sending = True
        try:
            for stream_name, ops in batch.items():
                if ops:
                    await self._send_stream_ops(stream_name, ops)
        finally:
            self._stream_flush_sending = False
            self._last_stream_time = time.monotonic()
        if self._stream_batch:
            # Queued while this task was sending: no new task was scheduled
            # (this one was still pending), so schedule it now.
            self._stream_flush_task = asyncio.ensure_future(
                self._flush_stream_batch(MIN_STREAM_INTERVAL_S)
            )

    async def _send_terminal_stream_op(self, stream_name: str, op: dict) -> None:
        """Send a terminal op (``done``, ``error``) after the stream's queued ops (#3227).

        ``stream_to``/``stream_text`` queue an op that lands inside the rate
        window and flush it from a task. A terminal op sent directly would
        overtake that op, so the client would get content for a stream it has
        already finalised. Before the terminal op:

        - If the flush task is sending, it owns a batch taken before this
          call, possibly holding this stream's op: wait for it (``asyncio.wait``:
          cancelling this caller doesn't cut the batch short, and a send
          failure stays the flush task's own), then look
          again, since it may have scheduled a successor.
        - Otherwise take this stream's queued ops out of the batch and send
          them here. If no other stream has queued ops, the sleeping flush
          task has nothing left to do and is cancelled; if others do, it
          keeps running for them.
        """
        while True:
            task = self._stream_flush_task
            if task is None or task.done() or task is asyncio.current_task():
                break
            if getattr(self, "_stream_flush_sending", False):
                await asyncio.wait({task})
                continue
            if not any(ops for name, ops in self._stream_batch.items() if name != stream_name):
                task.cancel()
                self._stream_flush_task = None
            break

        queued = self._stream_batch.pop(stream_name, None)
        if queued:
            await self._send_stream_ops(stream_name, queued)
            self._last_stream_time = time.monotonic()
        await self._send_stream_ops(stream_name, [op])
