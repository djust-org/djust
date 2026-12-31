"""The ADR-034 interactive dropdown; import it from ``djust.components.interactive``.

Real concrete per-owner instances use the existing LiveComponent registry and
transport actions. The output-authoring pieces here (``Outputs``, the output
contracts and ``_emit``), the local action names and the observation markup are
framework-internal (owner decision Q4); only the names re-exported by
``djust.components.interactive`` are public.
"""

from __future__ import annotations

from collections.abc import Awaitable, Iterator, Sequence
from copy import deepcopy
import inspect
from types import FunctionType
from typing import Literal, NoReturn, Protocol, TypeVar, TypedDict
import uuid as _uuid

from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from djust._internal.state.component_subscriptions import (
    SOURCE_PARAMETER,
    ComponentDeclaration,
    OutputContract,
    subscribe,
)
from djust.decorators import event_handler
from djust.live_view import LiveView
from .base import LiveComponent
from .utils import csp_strict

#: The native dropdown's popover placement, as it has always been written (#3979: the
#: default, inline mode; ``.dj-dropdown-menu__content--popover`` is the strict-CSP twin).
_POPOVER_PLACEMENT = (
    ' style="position:fixed;inset:0;margin:auto;width:max-content;height:max-content"'
)


class _ActionRequired(TypedDict):
    label: str
    value: str


class ActionItem(_ActionRequired, total=False):
    disabled: bool


class SeparatorItem(TypedDict):
    separator: Literal[True]


class SelectedCallback(Protocol):
    def __call__(
        self, owner: NoReturn, /, *, component: DropdownMenu, value: str
    ) -> None | Awaitable[None]: ...


class ToggledCallback(Protocol):
    def __call__(
        self, owner: NoReturn, /, *, component: DropdownMenu, open: bool
    ) -> None | Awaitable[None]: ...


Selected = TypeVar("Selected", bound=SelectedCallback)
Toggled = TypeVar("Toggled", bound=ToggledCallback)
D = TypeVar("D", bound="DropdownMenu")
_SELECTED = OutputContract("selected", (("value", str),))
_TOGGLED = OutputContract("toggled", (("open", bool),))
_SOURCE = frozenset({SOURCE_PARAMETER})

#: The longest collection key ``sync()`` accepts (#4046): keys are saved with
#: the view's state, so they are bounded like a child slot's.
MAX_KEY_LENGTH = 128

#: How many keys a collection's record remembers besides its live members
#: (#4046): rows other tabs show and removed rows. The oldest go first; a
#: removed row forgotten this way answers to its old id again if it returns.
MAX_REMEMBERED = 512


class EventRefused(ValueError):
    """A component refused an event's input: not an error of the application.

    Raised by a component's own action (an unknown or disabled selection, a
    toggle of a browser-owned menu, an invalid visibility report) before it
    changes anything. Every transport answers it as a refused event: 400
    ``{"error": "Event rejected"}`` on the HTTP fallback, an error frame on the
    WebSocket and SSE (#4046). A ``ValueError``, so existing callers that catch
    one still do.
    """


def _check_persist(persist: object) -> None:
    """``"server"`` (the default: saved with the view) or ``False`` (#4046)."""
    if persist is not False and (type(persist) is not str or persist != "server"):
        raise TypeError(
            'An interactive component\'s persist is "server" (the default) or False; '
            "its state is never kept by the browser"
        )


class Outputs:
    def __init__(self, source: ComponentDeclaration) -> None:
        self._source = source

    def selected(self, callback: Selected) -> Selected:
        """After a valid selection, with the chosen item's value."""
        return subscribe(self._source, _SELECTED, callback)

    def toggled(self, callback: Toggled) -> Toggled:
        """After the menu opens or closes, with its new visibility."""
        return subscribe(self._source, _TOGGLED, callback)


class DropdownMenu(ComponentDeclaration, LiveComponent):
    """Concrete descriptor and bound object share their actual Python type."""

    _djust_fingerprint_state = True
    component_id: str

    def __init__(
        self,
        *,
        label: str,
        items: list[ActionItem | SeparatorItem],
        visibility: Literal["server", "client"] = "server",
        persist: Literal["server", False] = "server",
    ) -> None:
        if visibility not in ("server", "client"):
            raise ValueError("Dropdown visibility must be server or client")
        _check_persist(persist)
        if type(label) is not str:
            raise TypeError("Dropdown label must be a string")
        values: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                raise TypeError("Dropdown items must be typed action or separator dictionaries")
            if "separator" in item:
                if set(item) != {"separator"} or item.get("separator") is not True:
                    raise TypeError("Separators contain only separator=True")
                continue
            if set(item) - {"label", "value", "disabled"} or not {"label", "value"} <= set(item):
                raise TypeError("Action items require label/value and optional disabled")
            value = item.get("value")
            if type(value) is not str or not value or type(item.get("label")) is not str:
                raise TypeError("Action labels and nonempty values must be strings")
            if type(item.get("disabled", False)) is not bool:
                raise TypeError("Action disabled must be a boolean")
            if value in values:
                raise ValueError("Dropdown action values must be unique")
            values.add(value)
        ComponentDeclaration.__init__(self, type(self), (_SELECTED, _TOGGLED))
        LiveComponent.__init__(self, component_id="cmp_" + _uuid.uuid4().hex)
        self._label = label
        self._items = deepcopy(items)
        self._open = False
        self._selected = ""
        self._visibility = visibility
        self._observation_lifetime = "obs_" + _uuid.uuid4().hex
        self._observation_sequence = 0
        self._observation_registered = False
        self._declaration: DropdownMenu | None = None
        #: Whether the declaration's state is saved with the view (#4046).
        self._persist: Literal["server", False] = persist
        #: Whether ``component_id`` is derived from the declaration (an
        #: explicit-exposure owner) rather than random (#4046).
        self._derived_id = False
        # Keyed-collection membership (ADR-034 C3). A member is created by
        # its bound collection's ``sync()``, never by a class declaration.
        self._collection: DropdownMenuCollection | None = None
        self._member_key = ""
        #: The member's lifetime within its collection key (#4046).
        self._born = 0
        self.on = Outputs(self)

    @classmethod
    def collection(cls, *, persist: Literal["server", False] = "server") -> DropdownMenuCollection:
        """Declare a keyed collection of dropdowns (ADR-034 D5, owner decision Q6).

        Members are supplied by ``self.<name>.sync([(key, DropdownMenu(...)), ...])``;
        ``@<name>.on.selected`` receives whichever member emitted, whose
        ``component.key`` is its collection key. ``persist=False``: the
        members' state is not saved with the view (#4046).
        """
        if cls is not DropdownMenu:
            raise TypeError("DropdownMenu.collection() must be called on DropdownMenu itself")
        return DropdownMenuCollection(persist=persist)

    def __get__(self: D, obj: LiveView | None, objtype: type[LiveView] | None = None) -> D:
        if obj is None:
            return self
        if not isinstance(obj, LiveView) or self._owner not in type(obj).__mro__:
            raise TypeError("Interactive components require their declaring LiveView owner")
        existing = obj._component_bindings.get(self._name)
        if existing is not None:
            if not isinstance(existing, type(self)) or existing._declaration is not self:
                raise RuntimeError("Interactive binding no longer matches its declaration")
            return existing
        bound = type(self)(label=self.label, items=self.items, visibility=self.visibility)
        bound._declaration = self
        bound._persist = self._persist
        from djust._internal.state.component_state import derive_identity

        derive_identity(obj, bound, self._name, None, 0)
        bound.set_parent(obj)
        obj._component_bindings[self._name] = bound
        obj._register_component(bound, attr_name=self._name)
        return bound

    def __set__(self, obj: object, value: object) -> None:
        raise TypeError(
            "Interactive bindings cannot be replaced by application or restored attributes"
        )

    @property
    def key(self) -> str:
        """Read-only: the declared attribute name, or the collection key of a member."""
        if self._collection is not None:
            return self._member_key
        return self._declaration._name if self._declaration is not None else self._name

    @property
    def _source_name(self) -> str:
        """The declaration a subscription names: this menu's, or its collection's."""
        if self._collection is not None:
            declaration = self._collection._declaration
            return declaration._name if declaration is not None else ""
        return self.key

    @property
    def label(self) -> str:
        """The trigger button's text."""
        return self._label

    @property
    def items(self) -> list[ActionItem | SeparatorItem]:
        # Configuration is constructor-owned for the fixed-component pilot.
        # Do not expose shared mutable containers or replay stale configuration.
        return deepcopy(self._items)

    @property
    def visibility(self) -> Literal["server", "client"]:
        """Who owns open/closed: the server, or the browser's native popover."""
        return self._visibility

    @property
    def open(self) -> bool:
        """Whether a server-owned menu is open; Python may read and set it."""
        if self.visibility == "client":
            raise ValueError("Visibility is client-owned; use the toggled observation payload")
        return self._open

    @open.setter
    def open(self, value: bool) -> None:
        self._bound_owner()
        if self.visibility == "client":
            raise ValueError("Visibility is client-owned; Python cannot assign open")
        if type(value) is not bool:
            raise TypeError("Dropdown open must be a boolean")
        self._open = value

    @property
    def selected(self) -> str:
        """The last selected item's value, or ``""``."""
        return self._selected

    @property
    def state(self) -> dict[str, object]:
        return {
            "open": self._open if self.visibility == "server" else False,
            "selected": self.selected,
        }

    def _observes_toggle(self) -> bool:
        from djust._internal.state.component_subscriptions import compile_subscriptions

        owner = self._bound_owner()
        return any(
            binding.component == self._source_name and binding.output == "toggled"
            for binding in compile_subscriptions(type(owner))
        )

    def _renew_observation_lifetime(self) -> None:
        self._bound_owner()
        self._observation_lifetime = "obs_" + _uuid.uuid4().hex
        self._observation_sequence = 0
        self._observation_registered = False

    @event_handler(parameter_policy="strict", coerce_types=False)
    async def observe_toggle(self, open: bool, sequence: int, lifetime: str) -> None:
        """Report a client-owned popover's visibility; emits ``toggled`` if observed."""
        self._bound_owner()
        if self.visibility != "client":
            raise EventRefused("Visibility observations require client-owned mode")
        if not self._observes_toggle():
            raise EventRefused("Visibility observation has no declared subscription")
        if (
            type(open) is not bool
            or type(sequence) is not int
            or not 1 <= sequence <= 2**53 - 1
            or type(lifetime) is not str
        ):
            raise EventRefused("Invalid visibility observation")
        if lifetime != self._observation_lifetime or sequence <= self._observation_sequence:
            return
        from asgiref.sync import sync_to_async
        from djust.state_backends import get_backend

        if not await sync_to_async(get_backend()._claim_observation)(lifetime, sequence):
            return
        self._observation_sequence = sequence
        await self._emit(_TOGGLED, {"open": open})

    def _bound_owner(self) -> LiveView:
        owner = self._parent
        collection = self._collection
        if collection is not None:
            if (
                not isinstance(owner, LiveView)
                or not self._mounted
                or collection._view is not owner
                or collection._members.get(self._member_key) is not self
                or owner._components.get(self.component_id) is not self
            ):
                raise RuntimeError(
                    "Interactive component is unbound, stale or belongs to another owner"
                )
            collection._bound_owner()
            return owner
        if (
            not isinstance(owner, LiveView)
            or self._declaration is None
            or not self._mounted
            or owner._component_bindings.get(self.key) is not self
            or owner._components.get(self.component_id) is not self
            or inspect.getattr_static(type(owner), self.key, None) is not self._declaration
        ):
            raise RuntimeError(
                "Interactive component is unbound, stale or belongs to another owner"
            )
        return owner

    async def _emit(self, output: OutputContract, payload: dict[str, object]) -> None:
        from djust.validation import get_strict_handler_contract
        from djust.websocket_utils import _call_handler
        from djust._internal.state.component_subscriptions import (
            compile_subscriptions,
            is_component_subscription,
        )

        owner = self._bound_owner()
        if not any(item is output for item in self.outputs):
            raise TypeError("Output contract does not belong to this component")
        if set(payload) != {name for name, _ in output.payload} or any(
            type(payload[name]) is not kind for name, kind in output.payload
        ):
            raise TypeError("Output payload does not match its declared contract")
        # Revalidate effective class code before delivery (e.g. development
        # reload/replacement). Never execute an arbitrary callback descriptor.
        bindings = compile_subscriptions(type(owner))
        for binding in bindings:
            if binding.component != self._source_name or binding.output != output.name:
                continue
            definition = inspect.getattr_static(owner, binding.callback, None)
            if (
                not isinstance(definition, FunctionType)
                or definition is not inspect.getattr_static(type(owner), binding.callback)
                or not is_component_subscription(definition)
            ):
                raise RuntimeError("Output callback no longer matches its validated declaration")
            callback = definition.__get__(owner, type(owner))
            # ADR-036 D5/D6: the callback's strict contract binds only the
            # declared output payload; the source component is framework context.
            bound = get_strict_handler_contract(callback, _SOURCE).bind(
                dict(payload), coerce=False, trusted={SOURCE_PARAMETER: self}
            )
            result = await _call_handler(callback, bound.kwargs, positional_args=bound.args)
            if inspect.isawaitable(result):
                result = await result
            if result is not None:
                raise TypeError("Output callbacks must return None")
            return

    @event_handler(parameter_policy="strict", coerce_types=False)
    async def toggle(self) -> None:
        """Open or close a server-owned menu; emits ``toggled``."""
        self._bound_owner()
        if self.visibility == "client":
            raise EventRefused("Visibility is client-owned")
        self.open = not self.open
        await self._emit(_TOGGLED, {"open": self.open})

    @event_handler(parameter_policy="strict", coerce_types=False)
    async def close(self) -> None:
        """Close an open server-owned menu; emits ``toggled``."""
        self._bound_owner()
        if self.visibility == "client":
            raise EventRefused("Visibility is client-owned")
        if self.open:
            self.open = False
            await self._emit(_TOGGLED, {"open": False})

    def _allowed(self, value: str) -> bool:
        return any(
            item.get("value") == value and not item.get("disabled", False) for item in self._items
        )

    @event_handler(parameter_policy="strict", coerce_types=False)
    async def select(self, value: str) -> None:
        """Choose an enabled item: validate it, record it, close; emits ``selected``."""
        self._bound_owner()
        if type(value) is not str:
            raise EventRefused("Selection must be a string")
        if not self._allowed(value):
            raise EventRefused("Unknown or disabled dropdown selection")
        self._selected, self._open = value, False
        await self._emit(_SELECTED, {"value": value})

    def _restore_state(self, state: object) -> None:
        """Restore state within this lifetime, without callbacks or identity changes."""
        self._bound_owner()
        if (
            type(state) is not dict
            or set(state) != {"open", "selected"}
            or type(state["open"]) is not bool
            or type(state["selected"]) is not str
        ):
            raise ValueError("Invalid interactive component state")
        opened, selected = state["open"], state["selected"]
        self._open = opened if self.visibility == "server" else False
        self._selected = selected if self._allowed(selected) else ""

    # -- the saved record (#4046) ---------------------------------------------
    # Only what the component owns: open, the selection and, for a client-owned
    # menu, the observation cursor that the rendered page carries. Never its
    # configuration, callbacks or identity (code and the declaration own them).

    def _record(self) -> list[object]:
        """``[open, selected, lifetime, sequence]``: JSON primitives only."""
        client = self.visibility == "client"
        return [
            False if client else self._open,
            self._selected,
            self._observation_lifetime if client else "",
            self._observation_sequence if client else 0,
        ]

    def _restore_record(self, record: list[object]) -> None:
        """Put a validated record back; emits nothing, runs no callback."""
        opened, selected, lifetime, sequence = record
        self._restore_state({"open": opened, "selected": selected})
        if (
            self.visibility == "client"
            and type(lifetime) is str
            and lifetime
            and type(sequence) is int
        ):
            # The lifetime the page that sent this event carries, so its
            # reports still match; the ledger stays the sequence's authority.
            self._observation_lifetime = lifetime
            self._observation_sequence = sequence
            self._observation_registered = False

    def render(self) -> str:
        self._bound_owner()
        from djust._internal.state.component_state import wire_id

        client_owned = self.visibility == "client"
        component_id = wire_id(self)
        popover_id = "popover-" + component_id
        trigger = (
            format_html(
                '<button type="button" class="dj-dropdown-menu__trigger" popovertarget="{}">{}</button>',
                popover_id,
                self.label,
            )
            if client_owned
            else format_html(
                '<button type="button" class="dj-dropdown-menu__trigger" dj-click="toggle" aria-expanded="{}">{}</button>',
                "true" if self.open else "false",
                self.label,
            )
        )
        content = format_html("{}", "")
        if client_owned or self.open:
            buttons = []
            for item in self._items:
                if "separator" in item:
                    buttons.append(format_html('<hr class="dj-dropdown-menu__divider"{}>', ""))
                else:
                    buttons.append(
                        format_html(
                            '<button type="button" class="dj-dropdown-menu__item" dj-click="select" dj-value-value="{}"{}>{}</button>',
                            item["value"],
                            format_html(" disabled{}", "") if item.get("disabled") else "",
                            item["label"],
                        )
                    )
            contents = format_html_join("", "{}", ((button,) for button in buttons))
            if client_owned:
                observation_attrs = format_html("{}", "")
                if self._observes_toggle():
                    if not self._observation_registered:
                        from djust.state_backends import get_backend

                        get_backend()._register_observation(self._observation_lifetime)
                        self._observation_registered = True
                    observation_attrs = format_html(
                        ' data-dj-observe-toggle="observe_toggle" data-dj-observe-lifetime="{}" data-dj-observe-sequence="{}"',
                        self._observation_lifetime,
                        self._observation_sequence,
                    )
                # The popover's placement: an inline style by default; under a strict CSP
                # (which refuses it) the `dj-dropdown-menu__content--popover` class of
                # components.css (#3979). A constant, never a caller's value.
                if csp_strict():
                    content_class, placement = (
                        "dj-dropdown-menu__content dj-dropdown-menu__content--popover",
                        "",
                    )
                else:
                    content_class = "dj-dropdown-menu__content"
                    placement = mark_safe(_POPOVER_PLACEMENT)
                content = format_html(
                    '<div id="{}" popover="auto" class="{}" data-dj-native-dropdown=""{}{}>{}</div>',
                    popover_id,
                    content_class,
                    placement,
                    observation_attrs,
                    contents,
                )
            else:
                content = format_html('<div class="dj-dropdown-menu__content">{}</div>', contents)
        rendered: str = format_html(
            '<div class="dj-dropdown-menu{}" data-component-id="{}">{}{}</div>',
            " dj-dropdown-menu--open" if not client_owned and self.open else "",
            component_id,
            trigger,
            content,
        )
        return rendered


C = TypeVar("C", bound="DropdownMenuCollection")


class DropdownMenuCollection(ComponentDeclaration):
    """A keyed collection of interactive dropdowns (ADR-034 D5, C3).

    Declared with ``DropdownMenu.collection()``; the class attribute is the
    declaration and ``self.<name>`` is this view's own bound collection. Its
    members come only from ``sync()``: ordered ``(key, DropdownMenu(...))``
    pairs whose declarations are configuration, copied and never bound
    (owner decision C3-Q5). ``@<name>.on.selected`` and ``.on.toggled`` receive
    the member that emitted; ``component.key`` is its collection key.
    """

    _djust_fingerprint_state = True
    #: Renders as a context value and persists as one session record.
    _djust_component_collection = True

    def __init__(self, *, persist: Literal["server", False] = "server") -> None:
        _check_persist(persist)
        ComponentDeclaration.__init__(self, DropdownMenu, (_SELECTED, _TOGGLED))
        self._declaration: DropdownMenuCollection | None = None
        self._view: LiveView | None = None
        self._members: dict[str, DropdownMenu] = {}
        self._order: list[str] = []
        self._persist: Literal["server", False] = persist
        #: Saved entries for keys this view does not hold as members now
        #: (#4046): rows another tab of the route shows, rows that stopped being
        #: built, and rows ``sync()`` removed (their generation one higher, so
        #: the key's next member gets a new identity). Carried in the record so
        #: a request that does not build a row never changes that row's id.
        #: key -> [generation, client, open, selected, lifetime, sequence].
        self._known: dict[str, list[object]] = {}
        #: Keys this view removed with ``sync()``: its save writes their new
        #: generation even over a newer stored copy (#4046).
        self._removed: set[str] = set()
        self.on = Outputs(self)

    def __get__(self: C, obj: LiveView | None, objtype: type[LiveView] | None = None) -> C:
        if obj is None:
            return self
        if not isinstance(obj, LiveView) or self._owner not in type(obj).__mro__:
            raise TypeError("Interactive collections require their declaring LiveView owner")
        existing = obj._component_bindings.get(self._name)
        if existing is not None:
            if not isinstance(existing, type(self)) or existing._declaration is not self:
                raise RuntimeError("Interactive binding no longer matches its declaration")
            return existing
        bound = type(self)(persist=self._persist)
        bound._declaration = self
        bound._view = obj
        obj._component_bindings[self._name] = bound
        return bound

    def __set__(self, obj: object, value: object) -> None:
        raise TypeError(
            "Interactive bindings cannot be replaced by application or restored attributes"
        )

    def _bound_owner(self) -> LiveView:
        view, declaration = self._view, self._declaration
        if (
            not isinstance(view, LiveView)
            or declaration is None
            or view._component_bindings.get(declaration._name) is not self
            or inspect.getattr_static(type(view), declaration._name, None) is not declaration
        ):
            raise RuntimeError(
                "Interactive collection is unbound, stale or belongs to another owner"
            )
        return view

    # -- the public collection API (owner decisions Q6, C3-Q2) -----------------

    @property
    def values(self) -> tuple[DropdownMenu, ...]:
        """The live members, in ``sync()`` order."""
        return tuple(self._members[key] for key in self._order)

    def get(self, key: str) -> DropdownMenu | None:
        """The live member for ``key``, or ``None`` if it is unknown or removed."""
        if type(key) is not str:
            return None
        return self._members.get(key)

    def __len__(self) -> int:
        """The number of current members."""
        return len(self._order)

    def __iter__(self) -> Iterator[DropdownMenu]:
        """The live members, in ``sync()`` order."""
        return iter(self.values)

    def sync(self, pairs: Sequence[tuple[str, DropdownMenu]]) -> None:
        """Reconcile the members with ordered ``(key, declaration)`` pairs.

        Everything is validated before anything changes. A retained key keeps
        its live member and state and takes the new label and items; a
        selection the new items no longer allow is cleared without emitting.
        A new key (or a retained key whose ``visibility`` changed) starts a new
        member lifetime; a missing key is removed, and its later events are
        refused. Reordering moves members, never their state.
        """
        view = self._bound_owner()
        if isinstance(pairs, (str, bytes)) or not isinstance(pairs, Sequence):
            raise TypeError("sync() takes a sequence of (key, DropdownMenu) pairs")
        plan: list[tuple[str, str, list[ActionItem | SeparatorItem], Literal["server", "client"]]]
        plan = []
        seen: set[str] = set()
        for pair in pairs:
            if type(pair) is not tuple or len(pair) != 2:
                raise TypeError("sync() takes a sequence of (key, DropdownMenu) pairs")
            key, declaration = pair
            if type(key) is not str or not key:
                raise TypeError("Collection keys must be nonempty strings")
            if len(key) > MAX_KEY_LENGTH and self._saves(view):
                raise ValueError(
                    "Collection keys are at most %d characters when the collection's state "
                    "is saved (persist=False lifts the limit)" % MAX_KEY_LENGTH
                )
            if key in seen:
                raise ValueError("Duplicate collection key in sync()")
            if not isinstance(declaration, DropdownMenu):
                raise TypeError("sync() members must be DropdownMenu declarations")
            seen.add(key)
            plan.append((key, declaration.label, declaration.items, declaration.visibility))

        members: dict[str, DropdownMenu] = {}
        created: list[DropdownMenu] = []
        updates: list[tuple[DropdownMenu, str, list[ActionItem | SeparatorItem]]] = []
        for key, label, items, visibility in plan:
            member = self._members.get(key)
            if member is not None and member.visibility == visibility:
                updates.append((member, label, items))
            else:
                member = self._new_member(key, label, items, visibility)
                created.append(member)
            members[key] = member
        for key, member in self._members.items():
            if members.get(key) is not member:
                self._retire(view, member)
                # A removal this view observed: the key's next member is a
                # new generation, so this member's ids stay refused (#4046).
                self._remember(
                    key, [member._born + 1, member.visibility == "client", False, "", "", 0]
                )
                self._removed.add(key)
        for member, label, items in updates:
            member._label, member._items = label, items
            if not member._allowed(member._selected):
                member._selected = ""
        adopted = [(member, self._install(view, member)) for member in created]
        self._members = members
        self._order = [key for key, *_ in plan]
        for member, saved in adopted:
            if saved is not None:
                member._restore_record(saved)

    # -- members -----------------------------------------------------------------

    def _new_member(
        self,
        key: str,
        label: str,
        items: list[ActionItem | SeparatorItem],
        visibility: Literal["server", "client"],
    ) -> DropdownMenu:
        member = DropdownMenu(label=label, items=items, visibility=visibility)
        member._collection = self
        member._member_key = key
        return member

    def _install(self, view: LiveView, member: DropdownMenu) -> list[object] | None:
        """Register a new member; return the saved state it adopts, if any
        (applied by the caller once the member is in ``_members``)."""
        from djust._internal.state.component_state import derive_identity

        name = self._declaration._name if self._declaration is not None else ""
        member._persist = self._persist
        saved = self._known.pop(member._member_key, None)
        self._removed.discard(member._member_key)
        adopt = saved is not None and saved[1] == (member.visibility == "client")
        if saved is None:
            member._born = 0
        else:
            # Another visibility is another member: a new generation.
            member._born = saved[0] if adopt else saved[0] + 1  # type: ignore[assignment,operator]
        derive_identity(view, member, name, member._member_key, member._born)
        if view._components.get(member.component_id) is not None:
            raise ValueError("Interactive component identity collision")
        member.set_parent(view)
        view._register_component(member, attr_name=name or None)
        return saved[2:] if adopt else None  # type: ignore[index]

    def _retire(self, view: LiveView, member: DropdownMenu) -> None:
        if view._components.get(member.component_id) is member:
            view._components.pop(member.component_id)
        LiveComponent.unmount(member)

    # -- the saved record (#4046) ---------------------------------------------

    def _saves(self, view: LiveView) -> bool:
        """Whether this collection's record is saved with ``view``'s state."""
        return self._persist == "server"

    def _remember(self, key: str, entry: list[object]) -> None:
        self._known.pop(key, None)
        self._known[key] = entry
        while len(self._known) > MAX_REMEMBERED:
            self._known.pop(next(iter(self._known)))

    def _record(self) -> dict[str, object]:
        """``{"members": {key: [generation, client, open, selected, lifetime,
        sequence]}}``: every live member, then the remembered keys (rows this
        request did not build, and removed rows). Never the configuration
        (``sync()`` supplies it)."""
        members: dict[str, object] = {
            key: [m._born, m.visibility == "client", *m._record()]
            for key, m in ((key, self._members[key]) for key in self._order)
        }
        for key, entry in self._known.items():
            members.setdefault(key, list(entry))
        return {"members": members}

    def _restore_record(self, record: dict[str, object]) -> None:
        """Put a validated record back over the members ``mount()`` built.

        A live member whose key the record holds takes its saved generation
        and, with the same visibility, its state. The other saved keys are
        remembered: a later ``sync()`` that builds one adopts it, and the next
        save carries it on unchanged. A record never creates a member.
        """
        view = self._bound_owner()
        made_by_mount = self._known
        self._known = {key: list(entry) for key, entry in record["members"].items()}  # type: ignore[attr-defined]
        for key, entry in made_by_mount.items():
            self._known.setdefault(key, entry)
        for key in list(self._order):
            member = self._members[key]
            self._retire(view, member)
            fresh = self._new_member(key, member.label, member._items, member.visibility)
            saved = self._install(view, fresh)
            self._members[key] = fresh
            if saved is not None:
                fresh._restore_record(saved)

    @property
    def state(self) -> dict[str, object]:
        """Membership, order, configuration and member state (change detection)."""
        return {
            "members": [
                (key, m.component_id, m.label, m._items, m.visibility, m.state)
                for key, m in ((key, self._members[key]) for key in self._order)
            ]
        }

    def _renew_observation_lifetimes(self) -> None:
        for member in self.values:
            if member.visibility == "client":
                member._renew_observation_lifetime()
