"""
Server-side helper for building JS Command chains.

``djust.js.JS`` mirrors Phoenix LiveView's ``Phoenix.LiveView.JS`` module:
build up a chain of DOM operations server-side, stringify it, and bind
it to an attribute like ``dj-click``. When the user triggers the event
the client runs the chain locally without a server round-trip.

Example::

    from djust.js import JS

    class ModalView(LiveView):
        def mount(self, request, **kwargs):
            self.open_modal = JS.show("#modal").add_class("active", to="#overlay")
            self.close_modal = JS.hide("#modal").remove_class("active", to="#overlay")

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context.update(open_modal=self.open_modal, close_modal=self.close_modal)
            return context

    # In the template:
    #   <button dj-click="{{ open_modal }}">Open modal</button>
    #   <button dj-click="{{ close_modal }}">Close modal</button>

Every chain method returns a **new** ``JSChain`` so chains are safe to
share across template calls. ``str(chain)`` emits a JSON array that the
client's ``window.djust.js`` interpreter understands, and the value is
wrapped in Django's ``SafeString`` so Django's auto-escape machinery
doesn't double-encode the quotes (JSON strings already escape).

Eleven commands are supported, matching Phoenix LiveView 1.0:

* ``show`` / ``hide`` / ``toggle`` — visibility toggles
* ``add_class`` / ``remove_class`` — class list mutations
* ``transition`` — apply a CSS class for a duration (used for animations)
* ``dispatch`` — fire a ``CustomEvent`` on the target
* ``focus`` — move keyboard focus
* ``set_attr`` / ``remove_attr`` — attribute mutations
* ``push`` — send a server event (like ``dj-click="search"`` but in a chain)

Every command accepts a ``to``, ``inner``, or ``closest`` keyword to
target a different element than the event origin:

* ``to="#id"``   — absolute CSS selector (document.querySelectorAll)
* ``inner=".x"`` — scoped to the event origin's children
* ``closest=".m"`` — walk up the DOM from the origin to find a match

See ``docs/website/guides/js-commands.md`` for the full reference.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from django.utils.safestring import mark_safe

_SAFE_TAG_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_DISALLOWED_TAGS = frozenset({"script", "style", "iframe", "object", "embed", "link", "meta"})
_SAFE_ATTR_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_:-]*$")
_DISALLOWED_ATTRS = frozenset({"style", "srcdoc", "href", "src", "action", "formaction"})


def _validate_optimistic_insert_args(
    *,
    to: Optional[str],
    inner: Optional[str],
    closest: Optional[str],
    text: Optional[str],
    template: Optional[str],
    fields: Optional[Dict[str, str]],
    from_input: Optional[str],
    tag: str,
    class_name: str,
    attrs: Optional[Dict[str, str]],
    clear_input: bool,
) -> Dict[str, Any]:
    args = _normalise_target(to=to, inner=inner, closest=closest)
    if template is not None:
        if not isinstance(template, str) or not template.strip():
            raise ValueError("template must be a non-empty CSS selector for a <template> element.")
        args["template"] = template
    else:
        tag_lower = str(tag).lower()
        if not _SAFE_TAG_RE.match(tag_lower) or tag_lower in _DISALLOWED_TAGS:
            raise ValueError(f"Unsafe or invalid HTML tag for optimistic list item: {tag!r}")
        args["tag"] = tag_lower
    if text is not None:
        args["text"] = str(text)
    if from_input is not None:
        args["from_input"] = str(from_input)
    if fields is not None:
        if not isinstance(fields, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in fields.items()
        ):
            raise ValueError(
                "fields must be a dict[str, str] mapping field names to selectors or literals."
            )
        args["fields"] = dict(fields)
    if class_name:
        args["class_name"] = str(class_name)
    if attrs is not None:
        clean_attrs: Dict[str, str] = {}
        for k, v in attrs.items():
            kl = str(k).lower()
            if not _SAFE_ATTR_RE.match(str(k)) or kl.startswith("on") or kl in _DISALLOWED_ATTRS:
                raise ValueError(f"Disallowed attribute on optimistic list item: {k!r}")
            clean_attrs[str(k)] = str(v)
        args["attrs"] = clean_attrs
    if clear_input:
        args["clear_input"] = True
    return args


def _normalise_target(
    to: Optional[str] = None,
    inner: Optional[str] = None,
    closest: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the target kwargs dict.

    At most one of ``to`` / ``inner`` / ``closest`` may be supplied; if
    none is set the command targets the event origin element itself.

    Returns ``Dict[str, Any]`` (not ``Dict[str, str]``): callers extend the
    dict with non-string op args — ``time`` (int), ``attr`` (list), ``detail``
    (dict), ``bubbles`` (bool) — before passing it to ``_append``.
    """
    supplied = [k for k in ("to", "inner", "closest") if locals()[k]]
    if len(supplied) > 1:
        raise ValueError(
            f"JS commands accept at most one of to=, inner=, closest= — got {', '.join(supplied)}"
        )
    out: Dict[str, Any] = {}
    if to:
        out["to"] = to
    if inner:
        out["inner"] = inner
    if closest:
        out["closest"] = closest
    return out


@dataclass(frozen=True)
class JSChain:
    """An immutable chain of JS Command operations.

    ``str(chain)`` emits a JSON-serialised list of ``[op, args]`` pairs,
    wrapped in ``SafeString`` so Django templates don't HTML-escape the
    quotes (the client parser needs them intact).
    """

    ops: List[List[Any]] = field(default_factory=list)

    def _append(self, op: str, args: Dict[str, Any]) -> "JSChain":
        return JSChain(ops=self.ops + [[op, args]])

    # ------------------------------------------------------------------
    # Browser-local state
    # ------------------------------------------------------------------

    def set_local(self, key: str, value: str | bool, *, optimistic: bool = False) -> "JSChain":
        """Set a declared key in the invoking element's local scope.

        ``optimistic=True`` makes the write a guess about the chain's next
        ``push()``. When the server answers, the key takes the value the
        template declares in ``data-dj-local``. When the event fails, is
        dropped, or gets no answer, the previous value comes back.
        """
        args: Dict[str, Any] = {"key": key, "value": value}
        if optimistic:
            args["optimistic"] = True
        return self._append("set_local", args)

    def toggle_local(self, key: str, *, optimistic: bool = False) -> "JSChain":
        """Invert a declared boolean in the invoking element's local scope.

        ``optimistic`` works as for :meth:`set_local`.
        """
        args: Dict[str, Any] = {"key": key}
        if optimistic:
            args["optimistic"] = True
        return self._append("toggle_local", args)

    # ------------------------------------------------------------------
    # Optimistic list mutations (#4524)
    # ------------------------------------------------------------------

    def optimistic_append(
        self,
        to: Optional[str] = None,
        *,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        text: Optional[str] = None,
        template: Optional[str] = None,
        fields: Optional[Dict[str, str]] = None,
        from_input: Optional[str] = None,
        tag: str = "li",
        class_name: str = "",
        attrs: Optional[Dict[str, str]] = None,
        clear_input: bool = False,
    ) -> "JSChain":
        """Optimistically append a pending list item to the target container.

        Must be followed by ``.push(...)`` in the chain. The pending element
        uses ``textContent`` (never raw HTML injection), reconciles cleanly
        when the server answers, and rolls back automatically on error, rate
        limit, timeout, or disconnect (dispatching ``djust:optimistic-rollback``).
        """
        args = _validate_optimistic_insert_args(
            to=to,
            inner=inner,
            closest=closest,
            text=text,
            template=template,
            fields=fields,
            from_input=from_input,
            tag=tag,
            class_name=class_name,
            attrs=attrs,
            clear_input=clear_input,
        )
        return self._append("optimistic_append", args)

    def optimistic_prepend(
        self,
        to: Optional[str] = None,
        *,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        text: Optional[str] = None,
        template: Optional[str] = None,
        fields: Optional[Dict[str, str]] = None,
        from_input: Optional[str] = None,
        tag: str = "li",
        class_name: str = "",
        attrs: Optional[Dict[str, str]] = None,
        clear_input: bool = False,
    ) -> "JSChain":
        """Optimistically prepend a pending list item to the target container.

        Reconciliation and rollback work identically to :meth:`optimistic_append`.
        """
        args = _validate_optimistic_insert_args(
            to=to,
            inner=inner,
            closest=closest,
            text=text,
            template=template,
            fields=fields,
            from_input=from_input,
            tag=tag,
            class_name=class_name,
            attrs=attrs,
            clear_input=clear_input,
        )
        return self._append("optimistic_prepend", args)

    def optimistic_remove(
        self,
        to: Optional[str] = None,
        *,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        pending_class: str = "dj-optimistic-pending",
    ) -> "JSChain":
        """Optimistically hide/remove the target list item until the chain's ``push()`` settles.

        Keeps DOM child indices intact for VDOM patches while in flight and
        restores the element automatically on error, rate limit, timeout, or
        disconnect (dispatching ``djust:optimistic-rollback``).
        """
        args = _normalise_target(to=to, inner=inner, closest=closest)
        if pending_class and pending_class != "dj-optimistic-pending":
            args["pending_class"] = str(pending_class)
        return self._append("optimistic_remove", args)

    # ------------------------------------------------------------------
    # Visibility
    # ------------------------------------------------------------------

    def show(
        self,
        to: Optional[str] = None,
        *,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        display: Optional[str] = None,
        transition: Optional[str] = None,
        time: Optional[int] = None,
    ) -> "JSChain":
        """Set the target element's display to ``display`` (default ``block``)."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        if display is not None:
            args["display"] = display
        if transition is not None:
            args["transition"] = transition
        if time is not None:
            args["time"] = int(time)
        return self._append("show", args)

    def hide(
        self,
        to: Optional[str] = None,
        *,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        transition: Optional[str] = None,
        time: Optional[int] = None,
    ) -> "JSChain":
        """Set the target element's display to ``none``."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        if transition is not None:
            args["transition"] = transition
        if time is not None:
            args["time"] = int(time)
        return self._append("hide", args)

    def toggle(
        self,
        to: Optional[str] = None,
        *,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        display: Optional[str] = None,
    ) -> "JSChain":
        """Toggle the target element between hidden and shown."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        if display is not None:
            args["display"] = display
        return self._append("toggle", args)

    # ------------------------------------------------------------------
    # Class mutations
    # ------------------------------------------------------------------

    def add_class(
        self,
        names: str,
        *,
        to: Optional[str] = None,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
    ) -> "JSChain":
        """Add one or more space-separated CSS class names to the target."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        args["names"] = names
        return self._append("add_class", args)

    def remove_class(
        self,
        names: str,
        *,
        to: Optional[str] = None,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
    ) -> "JSChain":
        """Remove one or more space-separated CSS class names from the target."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        args["names"] = names
        return self._append("remove_class", args)

    def transition(
        self,
        names: str,
        *,
        to: Optional[str] = None,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        time: int = 200,
    ) -> "JSChain":
        """Apply ``names`` as CSS classes for ``time`` ms, then remove them.

        Used to trigger CSS transitions — e.g.
        ``JS.transition("fade-in", time=300)`` adds the ``fade-in`` class,
        waits 300 ms for the animation, then removes it again.
        """
        args = _normalise_target(to=to, inner=inner, closest=closest)
        args["names"] = names
        args["time"] = int(time)
        return self._append("transition", args)

    # ------------------------------------------------------------------
    # Attribute mutations
    # ------------------------------------------------------------------

    def set_attr(
        self,
        name: str,
        value: str,
        *,
        to: Optional[str] = None,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
    ) -> "JSChain":
        """Set an HTML attribute on the target element."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        args["attr"] = [name, value]
        return self._append("set_attr", args)

    def remove_attr(
        self,
        name: str,
        *,
        to: Optional[str] = None,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
    ) -> "JSChain":
        """Remove an HTML attribute from the target element."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        args["attr"] = name
        return self._append("remove_attr", args)

    # ------------------------------------------------------------------
    # Misc DOM ops
    # ------------------------------------------------------------------

    def focus(
        self,
        to: Optional[str] = None,
        *,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
    ) -> "JSChain":
        """Move keyboard focus to the target element."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        return self._append("focus", args)

    def dispatch(
        self,
        event: str,
        *,
        to: Optional[str] = None,
        inner: Optional[str] = None,
        closest: Optional[str] = None,
        detail: Optional[Dict[str, Any]] = None,
        bubbles: bool = True,
    ) -> "JSChain":
        """Fire a ``CustomEvent`` with the given name on the target."""
        args = _normalise_target(to=to, inner=inner, closest=closest)
        args["event"] = event
        if detail is not None:
            args["detail"] = detail
        args["bubbles"] = bool(bubbles)
        return self._append("dispatch", args)

    # ------------------------------------------------------------------
    # Server push
    # ------------------------------------------------------------------

    def push(
        self,
        event: str,
        *,
        value: Optional[Dict[str, Any]] = None,
        target: Optional[str] = None,
        page_loading: bool = False,
    ) -> "JSChain":
        """Send a server event as part of a JS command chain.

        This is the bridge between client-only JS Commands (fast, local)
        and server round-trips — use it when you need to mix
        "optimistically close the modal, then tell the server the user
        saved the form" in a single click handler.

        ``page_loading=True`` shows the navigation-level loading bar
        (``dj-page-loading`` elements) while the event is in flight.
        """
        args: Dict[str, Any] = {"event": event}
        if value is not None:
            args["value"] = value
        if target is not None:
            args["target"] = target
        if page_loading:
            args["page_loading"] = True
        return self._append("push", args)

    # ------------------------------------------------------------------
    # Custom commands (ADR-025)
    # ------------------------------------------------------------------

    @property
    def ext(self) -> "_JSExt":
        """Dynamic factory for user-registered custom commands (ADR-025).

        ``chain.ext.scroll_to(to="#top", smooth=True)`` appends the op
        ``["ext.scroll_to", {"to": "#top", "smooth": true}]``. The command
        implementation is registered client-side via
        ``window.djust.commands.register('scroll_to', fn)``; an op whose
        name was never registered fails on first invocation with a DEBUG
        error overlay (and ``console.error`` in production).

        Built-in names are blocked (``JS.ext.show`` raises
        ``AttributeError``) — use the strictly-typed built-in instead.
        """
        return _JSExt(self)

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def to_json(self) -> str:
        return json.dumps(self.ops, separators=(",", ":"))

    def __str__(self) -> str:
        return self.to_json()

    def __html__(self) -> str:
        """Return the JSON payload as a Django SafeString.

        NOTE on when this runs: the standard ``{{ cmd }}`` template path does
        NOT call ``__html__`` — ``JSChain`` is not a ``str`` subclass, so both
        Django's ``render_value_in_context`` and djust's Rust template engine
        ``str()``-coerce it (via ``__str__`` → raw ``to_json()``) and then
        auto-escape the result (the ``__html__``-must-be-a-str safety rule,
        #1660). ``__html__`` is reached only when a ``JSChain`` is passed
        *directly* to ``conditional_escape`` / ``format_html``.

        For that direct path this returns script-safe JSON:
        ``json.dumps`` does NOT escape ``<``, ``>``, or ``&`` — so a command
        argument carrying user data containing ``</script>`` would break out of
        an inline ``<script>`` block (finding #8, CWE-79). The payload is run
        through :func:`djust.security.escape_json_for_script`, which neutralizes
        those characters, making the output safe inside a ``<script>`` block.

        It is NOT safe to drop raw into an HTML attribute: the JSON still
        contains unescaped ``"`` (``json.dumps`` does not escape the double
        quote), which would close a ``"``-delimited attribute. Use the normal
        auto-escaped ``{{ cmd }}`` path for attribute contexts.
        """
        from .security.json_script import escape_json_for_script  # the defining module (#3820)

        return str(mark_safe(escape_json_for_script(self.to_json())))


class _JSExt:
    """Attribute-dynamic builder for ``ext.*`` custom command ops (ADR-025).

    Any snake_case attribute access returns a builder that appends
    ``["ext.<name>", args]`` to the underlying chain. Target kwargs
    (``to`` / ``inner`` / ``closest``) get the same exclusivity validation
    as built-ins; all other keyword arguments pass through as op args and
    must be JSON-serializable (validated at ``to_json()`` time).
    """

    def __init__(self, chain: JSChain):
        self._chain = chain

    def __getattr__(self, name: str) -> Callable[..., JSChain]:
        if name.startswith("_") or not name.isidentifier() or not name.islower():
            raise AttributeError(
                f"JS.ext has no attribute {name!r} (custom command names must "
                "be public snake_case identifiers)"
            )
        if name in _BUILTIN_OPS:
            raise AttributeError(
                f"JS.ext.{name} is not available — use JS.{name}() (built-in "
                "commands are not routable through the ext registry)"
            )
        chain = self._chain

        def _builder(
            to: Optional[str] = None,
            *,
            inner: Optional[str] = None,
            closest: Optional[str] = None,
            **params: Any,
        ) -> JSChain:
            args = _normalise_target(to=to, inner=inner, closest=closest)
            args.update(params)
            return chain._append(f"ext.{name}", args)

        return _builder


class _JSFactory:
    """Chain-starting factory — every public attribute is a class method
    that returns a fresh ``JSChain`` with the operation pre-appended.

    Usage::

        JS.show("#modal").add_class("active", to="#overlay")

    The factory is stateless; it's really just a typing convenience so
    call sites don't have to type ``JSChain().show(...)``.
    """

    # The factory's methods mirror JSChain's in both signature and
    # semantics — they just start from an empty chain.
    def show(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().show(*args, **kwargs)

    def hide(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().hide(*args, **kwargs)

    def toggle(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().toggle(*args, **kwargs)

    def add_class(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().add_class(*args, **kwargs)

    def remove_class(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().remove_class(*args, **kwargs)

    def transition(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().transition(*args, **kwargs)

    def set_attr(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().set_attr(*args, **kwargs)

    def remove_attr(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().remove_attr(*args, **kwargs)

    def focus(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().focus(*args, **kwargs)

    def dispatch(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().dispatch(*args, **kwargs)

    def push(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().push(*args, **kwargs)

    def set_local(self, key: str, value: str | bool, *, optimistic: bool = False) -> JSChain:
        return JSChain().set_local(key, value, optimistic=optimistic)

    def toggle_local(self, key: str, *, optimistic: bool = False) -> JSChain:
        return JSChain().toggle_local(key, optimistic=optimistic)

    def optimistic_append(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().optimistic_append(*args, **kwargs)

    def optimistic_prepend(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().optimistic_prepend(*args, **kwargs)

    def optimistic_remove(self, *args: Any, **kwargs: Any) -> JSChain:
        return JSChain().optimistic_remove(*args, **kwargs)

    @property
    def ext(self) -> _JSExt:
        """Start a chain with a custom command: ``JS.ext.scroll_to(to="#top")``."""
        return _JSExt(JSChain())


#: The built-in op names. Kept as an explicit
#: literal so `_JSExt` can veto them without introspecting `_JSFactory` (the
#: factory now also carries the non-op `ext` property); a test pins that this
#: set matches `_JSFactory`'s public methods.
_BUILTIN_OPS = frozenset(
    {
        "show",
        "hide",
        "toggle",
        "add_class",
        "remove_class",
        "transition",
        "set_attr",
        "remove_attr",
        "focus",
        "dispatch",
        "push",
        "set_local",
        "toggle_local",
        "optimistic_append",
        "optimistic_prepend",
        "optimistic_remove",
    }
)


JS = _JSFactory()

__all__ = ["JS", "JSChain"]
