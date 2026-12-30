"""Islands: regions of a LiveView's page that load their own data and update alone.

An island is a method of the view that returns the context of a small template::

    from djust.islands import island

    class Dashboard(LiveView):
        template_name = "dashboard.html"      # writes {{ revenue }} where it goes
        period = state("week")

        @island("dashboard/_revenue.html", lazy=True, poll=30)
        def revenue(self):
            return {"rows": Order.objects.for_period(self.period)}

The markup of an island is kept. A render of the page writes it again without
calling the method, until the island is *stale*:

* a value of the view the method reads has changed (:meth:`Island._names`);
* a table the method or its template read was written (:mod:`djust._held_rows`,
  which keeps one read set per island beside the view's own);
* ``self.revenue.refresh()``, a ``poll`` or a ``refresh_island`` event asked.

When a turn leaves the page's own state and rows as they were and only islands
are stale, the page is not rendered at all: ``get_context_data()`` does not run,
and each stale island is patched in place (``patch_island_subtree``, the ADR-032
splice). :func:`note_turn` takes that decision where every kind of turn already
decides whether to render (``_held_rows.rows_written``), and
:func:`sync_answer` and :func:`render_alone` act on it. Without the proof the
page renders as usual, so a missed shortcut costs time and never correctness.

Every load of a ``lazy`` island, and every load the browser asked for, runs as
background work of the view (``start_async``): the page and the event's answer go
out first, and the island shows what it has until then.
"""

from __future__ import annotations

import functools
import itertools
import json
import logging
import types
import weakref
from contextvars import ContextVar
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple, Union

from django.template.loader import get_template
from django.utils.html import format_html
from django.utils.safestring import SafeString, mark_safe

from . import _held_rows
from ._class_snapshot import namespace
from ._exposure import RESERVED_STATE_NAMES, ProviderContract
from .change_detection import deep_digest, fingerprints_by_content, object_leaf
from .turns import Turn, current_turn

__all__ = ["BoundIsland", "Island", "has_streaming_islands", "island"]

logger = logging.getLogger(__name__)

#: The view attribute holding its :class:`BoundIsland` objects, by name.
ISLANDS_ATTR = "_islands"
#: The view attribute holding the turn (weakly) that only has islands to render.
_ALONE_ATTR = "_djust_islands_alone"
#: The view attribute holding the turn (weakly) whose background work is captured.
_QUEUED_ATTR = "_djust_islands_queued"
#: The event a poll, a lazy island and a refresh button send.
REFRESH_EVENT = "refresh_island"

_PLAIN = (str, int, float, bool, bytes, type(None))
_MISSING = object()

#: Set by a background load for the rest of its task: the island whose markup the
#: task's result turn delivers. ``sync_to_async`` carries it back from the worker.
_arrived: "ContextVar[Optional[weakref.ref[BoundIsland]]]" = ContextVar(
    "djust_island_arrived", default=None
)


#: See :func:`template_names`.
_templates: Set[str] = set()


def island(
    template_name: str,
    *,
    lazy: bool = False,
    placeholder: Optional[str] = None,
    poll: Union[int, float, None] = None,
    depends_on: Iterable[str] = (),
    stream: bool = False,
    stream_timeout: float = 30.0,
) -> Callable[[Callable[..., Any]], "Island"]:
    """Declare a method of a LiveView as an island of its page.

    The method takes only ``self`` and returns the template's context as a dict.
    The page's template places the island with ``{{ method_name }}``.

    Args:
        template_name: The island's template. ``"page.html#name"`` names a
            ``{% partialdef name %}`` of a file (Django 6.0 or newer).
        lazy: Load it when it scrolls into view, not with the page, and always
            in the background.
        placeholder: The template shown until a lazy island has loaded. Its
            context holds ``failed``: whether the load raised.
        poll: Seconds between refreshes while the page is visible.
        depends_on: Names of view attributes the method reads in a way djust
            cannot see (``getattr(self, name)``). What the method and the view's
            methods it calls read as ``self.name`` is found without it.
        stream: Opt in to out-of-order HTTP streaming flush
            (``StreamingHttpResponse``) on initial page load instead of waiting
            for client hydration/scroll. Requires ``lazy=True``.
        stream_timeout: Seconds to wait for this island when streaming the
            initial HTTP response before emitting a timeout fallback.
    """
    if not isinstance(template_name, str) or not template_name:
        raise TypeError("@island needs the name of the island's template: @island('app/_box.html')")
    if placeholder is not None and not lazy:
        raise TypeError("@island(placeholder=...) needs lazy=True")
    if stream and not lazy:
        raise TypeError("@island(stream=True) needs lazy=True")
    if poll is not None and (isinstance(poll, bool) or not poll > 0):
        raise ValueError("@island(poll=...) takes a number of seconds above zero")
    if isinstance(stream_timeout, bool) or not stream_timeout > 0:
        raise ValueError("@island(stream_timeout=...) takes a number of seconds above zero")
    if isinstance(depends_on, str):
        depends_on = (depends_on,)
    names = frozenset(depends_on)

    def declare(loader: Callable[..., Any]) -> "Island":
        return Island(
            loader,
            template_name,
            lazy,
            placeholder,
            poll,
            names,
            stream=stream,
            stream_timeout=float(stream_timeout),
        )

    return declare


class Island:
    """The declaration ``@island`` leaves on the class; ``self.<name>`` is a :class:`BoundIsland`."""

    def __init__(
        self,
        loader: Callable[..., Any],
        template_name: str,
        lazy: bool,
        placeholder: Optional[str],
        poll: Union[int, float, None],
        depends_on: FrozenSet[str],
        *,
        stream: bool = False,
        stream_timeout: float = 30.0,
    ) -> None:
        from ._view_hooks import is_async_hook

        if not isinstance(loader, types.FunctionType):
            raise TypeError("@island decorates a method of a LiveView")
        if is_async_hook(loader):
            raise TypeError(f"@island method {loader.__name__!r} must be a plain def, not async")
        self.loader = loader
        self.template_name = template_name
        self.lazy = lazy
        self.placeholder = placeholder
        self.poll = poll
        self.depends_on = depends_on
        self.stream = stream
        self.stream_timeout = stream_timeout
        _templates.update(t.partition("#")[0] for t in (template_name, placeholder) if t)
        self.name = loader.__name__
        self._read_names: "weakref.WeakKeyDictionary[type, FrozenSet[str]]" = (
            weakref.WeakKeyDictionary()
        )
        self.__doc__ = loader.__doc__

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name
        own = owner.__dict__.get("_djust_context_providers", ())
        if not any(getattr(entry, "func", None) is _provider for entry in own):
            provider = functools.partial(_provider, owner)
            setattr(owner, "_djust_context_providers", (*own, provider))
        if not hasattr(owner, REFRESH_EVENT):
            setattr(owner, REFRESH_EVENT, _refresh_handler())

    def __get__(self, view: Any, owner: Optional[type] = None) -> Any:
        if view is None:
            return self
        islands = view.__dict__.setdefault(ISLANDS_ATTR, {})
        bound = islands.get(self.name)
        if bound is None or bound.declaration is not self:
            bound = islands[self.name] = BoundIsland(self, view)
        return bound

    def __set__(self, view: Any, value: Any) -> None:
        raise AttributeError(
            f"{type(view).__name__}.{self.name} is an island: change what its method reads, "
            f"or call self.{self.name}.refresh()"
        )

    def _names(self, view_class: type) -> FrozenSet[str]:
        """Every name the method may read off the view.

        All attribute names in its code and in the code of the view's methods
        and properties it names. That is a superset (``row.total`` adds
        ``total``), so an island may reload once too often, never too rarely.
        """
        names = self._read_names.get(view_class)
        if names is None:
            found = set(self.depends_on)
            pending: List[Any] = [self.loader.__code__]
            for name in self.depends_on:
                pending.extend(_code_of(view_class, name))
            seen = set()
            while pending:
                code = pending.pop()
                if code in seen:
                    continue
                seen.add(code)
                pending.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
                for name in code.co_names:
                    found.add(name)
                    pending.extend(_code_of(view_class, name))
            names = self._read_names[view_class] = frozenset(found)
        return names


def _code_of(view_class: type, name: str) -> List[types.CodeType]:
    """The code behind ``view_class.name`` when it is a method or property that is not
    ``LiveView``'s own: what the framework reads of itself says nothing about the data."""
    from .live_view import LiveView

    for klass in view_class.__mro__:
        member = namespace(klass).get(name)
        if member is None:
            continue
        if klass in LiveView.__mro__:
            return []
        for attr in ("fget", "func", "__func__"):  # property, cached_property, static/classmethod
            member = getattr(member, attr, member)
        while hasattr(member, "__wrapped__"):
            member = member.__wrapped__
        code = getattr(member, "__code__", None)
        return [code] if isinstance(code, types.CodeType) else []
    return []


class BoundIsland:
    """One view's island: ``self.<name>`` of a method declared with ``@island``."""

    #: ``_held_rows`` keeps an island's reads apart from its page's.
    _djust_island = True

    def __init__(self, declaration: Island, view: Any) -> None:
        self.declaration = declaration
        self.name = declaration.name
        self._view = view
        # Numbers the components its template builds apart from the page's (``_component_ids``).
        self._view_id = f"{getattr(view, '_view_id', None) or ''}:{self.name}"
        self._html: Optional[SafeString] = None
        self._inputs: Any = None
        #: Refreshes asked for, and the number of them the markup answers.
        self._asked = 0
        self._answered = 0
        self._failed = False
        #: The markup the last render of the page, or patch, put into it.
        self._shown: Optional[str] = None
        self._loads = itertools.count(1)
        self._stored = 0
        #: The background load has returned; its task ends after its result turn.
        self._returned = True

    def __repr__(self) -> str:
        return f"<BoundIsland {type(self._view).__name__}.{self.name}>"

    @property
    def loaded(self) -> bool:
        """Whether the island has data: false while a lazy one shows its placeholder."""
        return self._html is not None

    def refresh(self) -> None:
        """Load the island again with this turn; a lazy one, loaded or not, right after it."""
        self._asked += 1

    def render(self) -> SafeString:
        """The island's markup, loaded first if it is stale and not ``lazy``."""
        if self.due_now():
            self._load()
        return self._markup()

    __str__ = render

    # -- when to load -------------------------------------------------------

    def needs_load(self) -> bool:
        if self._asked > self._answered:
            return True
        if self._html is None:
            return not self.declaration.lazy or _loads_with_page(self._view)
        return self._inputs != self._current_inputs() or _held_rows.node_written(self)

    def due_now(self) -> bool:
        """Whether this turn has to load it. What a ``lazy`` one needs is queued instead."""
        if not self.needs_load():
            return False
        if not self.loads_later():
            return True
        self.load_in_background()
        return False

    def loads_later(self) -> bool:
        """A ``lazy`` island on a page whose connection can deliver a later load."""
        return self.declaration.lazy and _connected(self._view) and current_turn() is not None

    def _current_inputs(self) -> Tuple[Any, ...]:
        """What the method reads off the view, as fingerprints (the rule of ``@computed``)."""
        view = self._view
        state = view.__dict__
        framework = state.get("_framework_attrs") or frozenset()
        chosen = self.declaration.depends_on
        parts: List[Any] = []
        for name in sorted(self.declaration._names(type(view))):
            if name not in chosen and (name in framework or name in RESERVED_STATE_NAMES):
                continue
            if name not in state and not _is_state_field(type(view), name):
                continue
            value = getattr(view, name, _MISSING)
            if type(value) in _PLAIN:
                parts.append((name, value))
            elif fingerprints_by_content(value):
                parts.append((name, id(value), deep_digest(value)[0]))
            else:
                parts.append((name, object_leaf(value)))
        return tuple(parts)

    # -- loading ------------------------------------------------------------

    def _load(self, *, once: bool = False) -> None:
        """Call the method and render its template on this thread; raises what they raise.

        ``once``: a load that raised is not due again until something else changes.
        """
        number = next(self._loads)
        inputs, asked = self._current_inputs(), self._asked
        written = _held_rows.mark_generation(self)
        try:
            html = self._call()
        except Exception:
            if once:
                self._settle(inputs, asked, written)
            raise
        if number < self._stored:
            return  # a load that started later has finished already
        self._stored = number
        self._html = html
        self._failed = False
        self._settle(inputs, asked, written)

    def _call(self) -> SafeString:
        declaration = self.declaration
        with _held_rows.reading(self):
            context = declaration.loader(self._view)
            if not isinstance(context, dict):
                raise TypeError(
                    f"The island {type(self._view).__name__}.{self.name} must return a dict, "
                    f"the context of {declaration.template_name}, not {type(context).__name__}"
                )
            return self._render_template(declaration.template_name, context)

    def _settle(self, inputs: Any, asked: int, written: int) -> None:
        self._inputs = inputs
        self._answered = max(self._answered, asked)
        _held_rows.unmark(self, written)

    def _render_template(self, template_name: str, context: Dict[str, Any]) -> SafeString:
        from .components.base import _render_source_with_markers, _render_template_file

        # ``component_id`` keeps the {% if %} markers of two islands apart (#2686).
        context = {"component_id": f"island_{self.name}", **context}
        base_name, partial, _name = template_name.partition("#")
        if partial:
            # Django keeps no source for a part of a file, so it is drawn as an
            # include of that part, as a page whose template is one is.
            get_template(template_name)  # raises for a missing part
            html = _render_source_with_markers(
                "{% include " + json.dumps(template_name) + " %}", context, base_name
            )
        else:
            html = _render_template_file(template_name, context, type(self._view).__name__)
        # The markup of a template that escaped its own values.
        return mark_safe(html)  # nosec B308 B703

    def load_in_background(self) -> None:
        """Load once this turn has answered (``start_async``), unless such a load is on its way."""
        view = self._view
        task = f"island:{self.name}"
        if task in (getattr(view, "_async_tasks", None) or ()):
            return
        if not self._returned and task in (getattr(view, "_async_running", None) or ()):
            return
        queued = view.__dict__.get(_QUEUED_ATTR)
        if queued is not None and queued() is current_turn():
            return  # this turn's work is captured, with this load if it was due
        self._returned = False
        view.start_async(self._background_load, name=task)

    def _background_load(self) -> None:
        try:
            self._load(once=True)
        except Exception as exc:  # noqa: BLE001 - shown in the island, not as a page error
            from ._exposure_diagnostics import log_failure_for

            self._failed = True
            log_failure_for(
                logger,
                (self._view,),
                exc,
                "The island %s.%s failed to load: %s",
                type(self._view).__name__,
                self.name,
                exc,
                traceback=True,
            )
        finally:
            self._returned = True
        _arrived.set(weakref.ref(self))

    # -- markup -------------------------------------------------------------

    def _is_streaming_initial_get(self) -> bool:
        """Whether this island should emit a streaming placeholder + fill thunk."""
        return (
            self.declaration.lazy
            and self.declaration.stream
            and self._html is None
            and not self._failed
            and bool(self._view.__dict__.get("_djust_streaming_get", False))
            and not _connected(self._view)
        )

    def _register_stream_thunk(self) -> str:
        """Stash an out-of-order HTTP streaming fill thunk on the owning view."""
        import asyncio

        from asgiref.sync import sync_to_async
        from django.utils.html import escape

        from .sync_turn import sync_step

        slot_id = f"island-{self.name}"
        escaped_id = escape(slot_id)
        view = self._view
        request = getattr(view, "request", None)
        csp_nonce = getattr(request, "csp_nonce", None) if request is not None else None
        nonce_attr = f' nonce="{escape(csp_nonce)}"' if csp_nonce else ""
        declaration = self.declaration

        thunks = getattr(view, "_lazy_thunks", None)
        if thunks is None:
            thunks = []
            view._lazy_thunks = thunks
        if any(existing_id == slot_id for existing_id, _fn in thunks):
            return slot_id

        def _load_and_render() -> str:
            self._load(once=True)
            return str(self._markup())

        def _render_failure_placeholder() -> str:
            self._failed = True
            return str(self._markup())

        async def _island_stream_thunk() -> bytes:
            try:
                body = await asyncio.wait_for(
                    sync_to_async(sync_step(view, "render", _load_and_render))(),
                    timeout=declaration.stream_timeout,
                )
                status = "ok"
            except asyncio.TimeoutError:
                logger.warning(
                    "Streaming island %s.%s timed out after %.2fs",
                    type(view).__name__,
                    self.name,
                    declaration.stream_timeout,
                )
                if declaration.placeholder is not None:
                    body = await sync_to_async(
                        sync_step(view, "render", _render_failure_placeholder)
                    )()
                    status = "ok"
                else:
                    self._failed = True
                    body = f"Island {escape(self.name)} timed out."
                    status = "timeout"
            except Exception as exc:  # noqa: BLE001 - shown in the island, not as a page error
                from ._exposure_diagnostics import log_failure_for

                log_failure_for(
                    logger,
                    (view,),
                    exc,
                    "Streaming island %s.%s failed to load: %s",
                    type(view).__name__,
                    self.name,
                    exc,
                    traceback=True,
                )
                if declaration.placeholder is not None:
                    body = await sync_to_async(
                        sync_step(view, "render", _render_failure_placeholder)
                    )()
                    status = "ok"
                else:
                    self._failed = True
                    body = f"Island {escape(self.name)} failed to load."
                    status = "error"

            envelope = (
                f'<template id="djl-fill-{escaped_id}" data-target="{escaped_id}" '
                f'data-status="{status}"{nonce_attr}>{body}</template>'
                f"<script{nonce_attr}>window.djust&&window.djust.lazyFill&&"
                f'window.djust.lazyFill("{escaped_id}")</script>'
            )
            return envelope.encode("utf-8")

        thunks.append((slot_id, _island_stream_thunk))
        return slot_id

    def _markup(self) -> SafeString:
        declaration = self.declaration
        if self._is_streaming_initial_get():
            slot_id = self._register_stream_thunk()
            if declaration.placeholder is not None:
                placeholder_html = self._render_template(declaration.placeholder, {"failed": False})
            else:
                placeholder_html = format_html('<div aria-busy="{}"></div>', "true")
            request = getattr(self._view, "request", None)
            csp_nonce = getattr(request, "csp_nonce", None) if request is not None else None
            if csp_nonce:
                return format_html(
                    '<dj-lazy-slot data-id="{}" data-trigger="flush" nonce="{}">'
                    '<div data-djust-island="{}">{}</div></dj-lazy-slot>',
                    slot_id,
                    csp_nonce,
                    self.name,
                    placeholder_html,
                )
            return format_html(
                '<dj-lazy-slot data-id="{}" data-trigger="flush">'
                '<div data-djust-island="{}">{}</div></dj-lazy-slot>',
                slot_id,
                self.name,
                placeholder_html,
            )

        content = self._html
        if content is None:
            if declaration.placeholder is not None:
                content = self._render_template(declaration.placeholder, {"failed": self._failed})
            else:
                content = format_html('<div aria-busy="{}"></div>', str(not self._failed).lower())
            if not self._failed:
                # An element of its own, with a tag no template uses, so the loaded
                # markup replaces it: a patch leaves ``dj-*`` attributes in place.
                content = format_html(
                    '<djust-loading dj-viewport-top="{}" dj-value-name="{}">{}</djust-loading>',
                    REFRESH_EVENT,
                    self.name,
                    content,
                )
        if declaration.poll is not None and (self._html is not None or self._failed):
            return format_html(
                '<div data-djust-island="{}" dj-poll="{}" dj-poll-interval="{}"'
                ' dj-value-name="{}">{}</div>',
                self.name,
                REFRESH_EVENT,
                max(1, int(declaration.poll * 1000)),
                self.name,
                content,
            )
        return format_html('<div data-djust-island="{}">{}</div>', self.name, content)


# ---------------------------------------------------------------------------
# The class: what a view declares, and what it adds to the page
# ---------------------------------------------------------------------------


def _is_state_field(view_class: type, name: str) -> bool:
    for klass in view_class.__mro__:
        member = namespace(klass).get(name)
        if member is not None:
            return bool(getattr(type(member), "_djust_state_field", False))
    return False


def declared(view_class: type) -> Dict[str, Island]:
    """The islands of ``view_class``, bases first; a name a subclass redefines is its own."""
    found: Dict[str, Any] = {}
    for klass in reversed(view_class.__mro__):
        for name, value in namespace(klass).items():
            if isinstance(value, Island):
                found[name] = value
            elif name in found:
                del found[name]
    return found


def has_streaming_islands(view_or_class: Any) -> bool:
    """Whether ``view_or_class`` declares any ``@island(..., lazy=True, stream=True)``."""
    view_class = view_or_class if isinstance(view_or_class, type) else type(view_or_class)
    if not _has_islands(view_class):
        return False
    return any(spec.stream for spec in declared(view_class).values())


def _provider(owner: type, view_class: type) -> ProviderContract:
    """The context provider (ADR-038 E2-0) of the islands ``owner`` is the first to declare."""
    mro = view_class.__mro__
    names = set()
    for name in declared(view_class):
        first = next(k for k in reversed(mro) if isinstance(namespace(k).get(name), Island))
        if first is owner:
            names.add(name)
    return ProviderContract(f"djust.islands.c{mro.index(owner)}", rendered=frozenset(names))


def provide(view: Any, context: Any) -> None:
    """Write the view's islands into its render context, loading the stale ones."""
    if not _has_islands(type(view)):
        return
    for name in declared(type(view)):
        bound = getattr(view, name)
        markup = bound.render()
        bound._shown = markup
        context._provide(context._djust_manifest[name], name, markup)


def _has_islands(view_class: type) -> bool:
    return any(
        getattr(entry, "func", None) is _provider
        for klass in view_class.__mro__
        for entry in klass.__dict__.get("_djust_context_providers", ())
    )


def template_names() -> FrozenSet[str]:
    """The template files of every island declared in this process, for the system checks."""
    return frozenset(_templates)


def _refresh_handler() -> Callable[..., None]:
    from .decorators import event_handler

    def refresh_island(self: Any, name: str = "") -> None:
        """Load an island of this page, or load it again."""
        if name not in declared(type(self)):
            logger.warning("refresh_island: %s has no such island", type(self).__name__)
            return
        bound = getattr(self, name)
        if _connected(self):
            bound.load_in_background()
        else:
            bound.refresh()

    handler: Callable[..., None] = event_handler(refresh_island)
    return handler


def _loads_with_page(view: Any) -> bool:
    """Whether a lazy island loads with this render.

    An event over the HTTP fallback is answered by a view built for that one
    request: it cannot know what the page has loaded, nor load anything later.
    """
    request = getattr(view, "request", None)
    return getattr(request, "method", None) == "POST" and not _connected(view)


def _connected(view: Any) -> bool:
    """Whether the view lives behind a WebSocket or an SSE stream."""
    state = view.__dict__
    return bool(state.get("_websocket_session_id") or state.get("_sse_session_id"))


def queue_stale(view: Any) -> None:
    """Queue the loads that are due in the background, before a turn's work is captured.

    An event's answer names the background work it started
    (:class:`djust._async_batch.AsyncBatch`), so its islands are looked at
    before that and not by the render after it.
    """
    islands = getattr(view, "__dict__", {}).get(ISLANDS_ATTR)
    if not islands:
        return
    for bound in list(islands.values()):
        if bound.loads_later():
            bound.due_now()
    turn = current_turn()
    if turn is not None:
        view.__dict__[_QUEUED_ATTR] = weakref.ref(turn)


# ---------------------------------------------------------------------------
# Rendering islands without their page
# ---------------------------------------------------------------------------


def note_turn(view: Any, page_changed: bool) -> bool:
    """The page's state is as it was before this turn: has it islands to render?

    Called by ``_held_rows.rows_written``, which is asked only when nothing the
    view holds has changed. ``page_changed``: rows the view read were written.
    """
    view.__dict__.pop(_ALONE_ATTR, None)
    stale = False
    outside = False
    for node in _held_rows._tree(view):
        if getattr(type(node), "_djust_island", False) and node.due_now():
            stale = True
            outside = outside or node._view is not view
    if stale and not outside:
        if not page_changed or not _held_rows.page_shows_written(view):
            _let_alone(view)
    return stale


def _let_alone(view: Any) -> None:
    turn = current_turn()
    if turn is not None and _may_patch(view):
        view.__dict__[_ALONE_ATTR] = weakref.ref(turn)


def _may_patch(view: Any) -> bool:
    """No embedded view to render, no full page asked for, and HTML as the format."""
    return (
        not getattr(view, "_child_views", None)
        and not getattr(view, "_force_full_html", False)
        and not getattr(view, "_changed_keys", None)
        and getattr(view, "_djust_renderer", None) is None
        and getattr(view, "_rust_view", None) is not None
    )


def _alone(view: Any, turn: Optional[Turn]) -> bool:
    noted = view.__dict__.get(_ALONE_ATTR)
    return noted is not None and turn is not None and noted() is turn and _may_patch(view)


def sync_answer(view: Any) -> Optional[bool]:
    """``_sync_state_to_rust``'s answer for a turn that leaves the page alone.

    ``True``: islands are to be rendered. ``False``: nothing is. ``None``: not
    such a turn, sync the page.
    """
    islands = view.__dict__.get(ISLANDS_ATTR)
    if not islands:
        return None
    turn = current_turn()
    if _alone(view, turn):
        return True
    if turn is None or turn.kind != "async" or turn.source != "result":
        return None
    arrived = _arrived.get()
    bound = arrived() if arrived is not None else None
    if bound is None or bound._view is not view or islands.get(bound.name) is not bound:
        return None
    # This turn delivers one island's load. ``handle_async_result`` is
    # application code and may have changed the page.
    _arrived.set(None)
    if getattr(view, "handle_async_result", None) is not None or not _may_patch(view):
        return None
    due = [other for other in list(islands.values()) if other.due_now()]
    if not due and bound._markup() == bound._shown:
        return False
    view.__dict__[_ALONE_ATTR] = weakref.ref(turn)
    return True


def render_alone(view: Any) -> Optional[Tuple[str, str, int]]:
    """Patch the islands that changed and nothing else: ``render_with_diff``'s answer.

    ``None`` when this turn renders the page, or when an island's place in the
    page is not exact (it is not on the page, or is there twice).
    """
    islands = view.__dict__.get(ISLANDS_ATTR)
    if not islands or not _alone(view, current_turn()):
        return None
    view.__dict__.pop(_ALONE_ATTR, None)
    rendered = [(bound, bound.render()) for bound in list(islands.values())]
    changed = [(bound, html) for bound, html in rendered if html != bound._shown]
    if not changed:
        # The frame that ends the turn still counts one version, with no patches.
        changed = rendered[:1]
    rust_view = view._rust_view
    patches: List[Any] = []
    page, version = "", 0
    for position, (bound, html) in enumerate(changed):
        answer = rust_view.patch_island_subtree(bound.name, str(html), position > 0)
        if answer is None:
            if position:
                # The tree holds patches the browser will not get: diff against nothing.
                rust_view.release_baseline()
            logger.debug("The island %r cannot be patched alone; full render", bound.name)
            return None
        page, found, version = answer
        patches += json.loads(found)
        _keep_shown(view, bound, html)
    view._changed_keys = None
    view._rust_render_timing = rust_view.get_render_timing()
    return page, json.dumps(patches), version


def _keep_shown(view: Any, bound: BoundIsland, html: SafeString) -> None:
    """Record ``html`` as synced, as a render of the page would: Rust has it already."""
    bound._shown = html
    for attribute, value in (
        ("_prev_context_refs", id(html)),
        ("_prev_context_immutables", html),
    ):
        kept = view.__dict__.get(attribute)
        if isinstance(kept, dict):
            kept[bound.name] = value
