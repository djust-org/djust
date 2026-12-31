"""Automatic server-side state: what a view sets on ``self`` survives (#4107).

A page view's public, saveable instance attributes are saved in the
server-side session after each event and put back after ``mount()`` on the
next request or reconnect. Nothing here grants client exposure: the values are
written from, and restored to, server-side attributes only. Template context,
the client projection, signed snapshots and debug payloads keep reading
declarations (ADR-038 D1).

The rules, in one place (``docs/adr/notes/038-amendment-automatic-server-state.md``):

* **Names** (:class:`_Names`): public ASCII identifiers that are not
  framework-owned, not reserved, not sensitive, and not a method, property or
  other descriptor of the class. A ``state()`` field takes part unless it
  states a ``persist`` of its own. The SAME predicate decides what is saved and
  what a stored envelope may put back.
* **Values**: every plain Python value, with its type
  (:func:`djust.serialization.encode_state_value`): the JSON types, ``tuple``,
  ``set``, ``frozenset``, ``Decimal``, dates and times, ``UUID``, ``bytes`` and
  enum members. Nothing is stringified and nothing is unpickled.
* **Whole or refused**: the state is never saved in part. Over its size limit
  the event's change is refused (:class:`StateLimitExceeded`, the #4095 path).
* **Reported**: an attribute that cannot be saved is skipped with a WARNING,
  once per view class and attribute, naming it and the fix; it is never turned
  into a string. Because something of the view is then missing from the store,
  the next request runs ``mount()`` again before the saved state is put back
  (1.3's ``__private_unsaved`` rule, for public and private attributes alike).
* **Private attributes** set by ``mount()`` are saved beside the public ones,
  as 1.3 saved them, so a later request can skip ``mount()``.
* **No versioning**: as in 1.3, saved state is applied to whatever code is
  running; a name that is now a method or property is skipped.
* **Binding**: the session, user, tenant and route, and the declared
  envelope's lifetime.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import time
import zlib
from inspect import getattr_static
from typing import Any, Callable, Dict, Optional, Tuple

from djust._internal.state import per_turn as _per_turn
from djust._class_snapshot import namespace
from djust._internal.exposure.core import (
    _NAME,
    _UNSAFE_KEYS,
    ExposureError,
    StateLimits,
    _class_facts,
    reserved_state_names,
)

logger = logging.getLogger("djust.automatic_state")

#: Envelope format. A reader discards any other.
_VERSION = 8
_KEY_PREFIX = "_djust_auto_"
_MISSING: Any = object()
#: Public names a transport sets per connection, and this module's own settings.
_NOT_STATE = frozenset(
    {"client_timezone", "automatic_state_max_kb", "automatic_state", "state_save_interval"}
)
#: The switch (#4128). Project: ``DJUST_AUTOMATIC_STATE`` (default on). View:
#: the class attribute ``automatic_state`` (None: the project's value).
SETTING = "DJUST_AUTOMATIC_STATE"
VIEW_ATTRIBUTE = "automatic_state"
#: The names Django's ``View.setup()`` sets on a dispatched view.
_VIEW_SETUP_NAMES = frozenset({"head"})
_PRIVATE = re.compile(r"_[A-Za-z][A-Za-z0-9_]*\Z", re.ASCII)
#: Framework slots that exist after ``mount()`` on some paths: never saved.
_PRIVATE_BOOKKEEPING = frozenset(
    {"_framework_attrs", "_user_private_keys", "_reactive_state", "_lazy_thunks", "_island_fills"}
)

#: Hard cap on a view's automatic state, encoded, and the size at which a
#: WARNING names the largest attributes. 512 KB stays under a Memcached item
#: (1 MB) once Django has encoded the session; ``db``, ``file`` and Redis hold
#: far more. Settings: ``DJUST_AUTOMATIC_STATE_MAX_KB`` /
#: ``DJUST_AUTOMATIC_STATE_WARN_KB``; per view: ``automatic_state_max_kb``.
DEFAULT_MAX_KB = 512
DEFAULT_WARN_KB = 100
_MAX_NODES = 200000
_MAX_DEPTH = 32

#: Reports already made, so each (class, attribute, kind) is reported once per
#: process. Bounded: emptied when full, which repeats a report.
_NOTICED: set = set()
_NOTICED_LIMIT = 4096


def _debug() -> bool:
    try:
        from django.conf import settings

        return bool(settings.configured and settings.DEBUG)
    except Exception:  # noqa: BLE001 — settings unavailable: behave as production
        return False


def _first_time(view: Any, name: str, kind: str) -> bool:
    owner = type(view)
    key = (owner.__module__, owner.__qualname__, name, kind)
    if key in _NOTICED:
        return False
    if len(_NOTICED) >= _NOTICED_LIMIT:
        _NOTICED.clear()
    _NOTICED.add(key)
    return True


def _report(view: Any, name: str, kind: str, reason: str, fix: str) -> None:
    """Tell the developer once that ``name`` is not kept. Never logs a value,
    never raises: an application that holds ``self.user = request.user`` keeps
    running."""
    if not _first_time(view, name, kind):
        return
    owner = type(view)
    logger.warning(
        "djust: %s.%s.%s is not saved between requests: %s. %s",
        owner.__module__,
        owner.__qualname__,
        name,
        reason,
        fix,
    )


def report_unsaved_page(view: Any, session_written: bool = False) -> None:
    """A page load whose session could not be updated: say so once per view
    class and outcome. Nothing of the view was saved for it.

    djust serves the page. ``session_written``: the application itself also
    wrote to the session in this request, so Django's session middleware will
    try to save it, fail the same way and answer 400 (``SessionInterrupted``).
    """
    if not _first_time(view, "", "session-update-400" if session_written else "session-update"):
        return
    owner = type(view)
    outcome = (
        "This request also wrote to the session itself, so Django's session middleware "
        "will fail to save it too and answer 400 (the session was deleted while the "
        "request was in progress)."
        if session_written
        else "The page is served; mount() runs again on its next request."
    )
    logger.warning(
        "djust: the state of %s.%s was not saved for this page load: the session could "
        "not be updated (it was deleted meanwhile, or the session store refused the "
        "write). %s",
        owner.__module__,
        owner.__qualname__,
        outcome,
    )


_FIX = (
    "mount() runs again on the next request to re-create it; to avoid that, keep "
    "only an id and load the value in handle_restore() or get_context_data()."
)
_FIX_ROWS = (
    "mount() runs again on the next request to query it; to avoid that, keep the "
    "filter values and query in handle_restore() or get_context_data()."
)


def _unsaveable(view: Any, name: str, value: Any, reason: str) -> None:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.sessions.backends.base import SessionBase
    from django.db.models import Manager
    from django.db.models.query import QuerySet
    from django.forms import BaseForm
    from django.http import HttpRequest
    from django.utils.functional import LazyObject, Promise

    if isinstance(value, (QuerySet, Manager)):
        _report(view, name, "rows", "a queryset is never saved", _FIX_ROWS)
    elif isinstance(
        value,
        (HttpRequest, SessionBase, LazyObject, Promise, BaseForm, AnonymousUser, AbstractBaseUser),
    ):
        # Belongs to one request (the request, its user, a lazy value, a form).
        _report(
            view,
            name,
            "request",
            "a %s belongs to one request and is never saved" % type(value).__name__,
            "mount() runs again on the next request and reads it from that request.",
        )
    else:
        _report(view, name, "type", reason, _FIX)


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _is_application_class(cls: type) -> bool:
    from djust._framework_code import is_djust_production_module

    module = getattr(cls, "__module__", "") or ""
    return not (
        cls is object
        or module == "builtins"
        or module == "django"
        or module.startswith("django.")
        or is_djust_production_module(module)
    )


def _assign_keys(view: Any, attribute: str) -> frozenset:
    value = getattr(view, attribute, None)
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return frozenset(key for key in value if isinstance(key, str))
    return frozenset()


def _unsaved_attrs(view_class: type) -> frozenset:
    """Names framework mixins rebuild in ``mount()`` and never save."""
    names: set = set()
    for owner in view_class.__mro__:
        declared = namespace(owner).get("_djust_unsaved_attrs")
        if isinstance(declared, frozenset):
            names.update(declared)
    return frozenset(names)


def _unsaved_prefixes(view_class: type) -> Tuple[str, ...]:
    """Private-name prefixes framework mixins keep ephemeral (``_djust_unsaved_prefixes``)."""
    prefixes: list = []
    for owner in view_class.__mro__:
        declared = namespace(owner).get("_djust_unsaved_prefixes")
        if isinstance(declared, tuple):
            prefixes.extend(p for p in declared if isinstance(p, str))
    return tuple(prefixes)


def _class_names(view_class: type) -> Tuple[Tuple[str, ...], frozenset]:
    """The class half of :class:`_Names`: unsaved prefixes and unsaved attributes."""
    return _unsaved_prefixes(view_class), _unsaved_attrs(view_class)


def _reserved_names(_live_view: type) -> frozenset:
    """Every name automatic state never saves for being reserved."""
    from djust.change_detection import CHANGE_DETECTION_IGNORED

    return reserved_state_names() | CHANGE_DETECTION_IGNORED | _UNSAFE_KEYS | _NOT_STATE


class _Names:
    """The name rule for one view: built once per save, asked per attribute."""

    __slots__ = ("view_class", "framework", "reserved", "floor", "skipped", "ephemeral")

    def __init__(self, view: Any) -> None:
        from djust._class_snapshot import class_fact
        from djust.live_view import LiveView
        from djust.serialization import _resolve_sensitive_fields

        self.view_class = type(view)
        # The class halves are kept per class while its dictionaries are
        # unchanged (#4409): every page load and mount built them again, three
        # times per mount, copying each class dictionary of the MRO.
        self.ephemeral, unsaved = class_fact(self.view_class, "automatic_state_names", _class_names)
        self.framework = getattr(view, "_framework_attrs", frozenset())
        # ``reserved_state_names()`` reads the ``LiveView`` class namespaces.
        self.reserved = class_fact(LiveView, "automatic_state_reserved", _reserved_names)
        self.floor = _resolve_sensitive_fields()  # memoized, invalidated by ``setting_changed``
        # Reset every render by design, declared never to change, or rebuilt
        # by a framework mixin (``_djust_unsaved_attrs``).
        self.skipped = (
            _assign_keys(view, "temporary_assigns") | _assign_keys(view, "static_assigns") | unsaved
        )

    def sensitive(self, name: str) -> bool:
        """The serialization floor: ``password``, ``is_staff``, ``is_superuser``
        and ``settings.DJUST_SENSITIVE_FIELDS`` (the explicit list, as in 1.3)."""
        return name in self.floor

    def private(self, name: Any) -> bool:
        """Whether ``name`` is an application ``_private`` attribute that may be
        saved and put back: a single leading underscore, not framework-owned,
        not a ``state()`` slot, and not a class-level method or descriptor."""
        if (
            type(name) is not str
            or len(name) > 128
            or not _PRIVATE.fullmatch(name)
            or name.startswith(("_djust_", "_state_"))
            or (self.ephemeral and name.startswith(self.ephemeral))
            or name in self.reserved
            or name in self.framework
            or name in _PRIVATE_BOOKKEEPING
        ):
            return False
        declared = getattr_static(self.view_class, name, _MISSING)
        if declared is _MISSING:
            return True
        kind = type(declared)
        return not any(hasattr(kind, hook) for hook in ("__get__", "__set__", "__delete__"))

    def application(self, name: Any) -> bool:
        """Whether ``name`` is an application attribute at all (sensitivity aside)."""
        if (
            type(name) is not str
            or len(name) > 128
            or not _NAME.fullmatch(name)  # no leading underscore, no dunder, ASCII
            or name in self.reserved
            or name in self.framework
            or name in self.skipped
        ):
            return False
        declared = getattr_static(self.view_class, name, _MISSING)
        if declared is _MISSING:
            return True
        for owner in self.view_class.__mro__:
            # A membership test, not a walk: one lookup, no copy of the class
            # dictionary per name (#3997; a lookup is atomic, #3151).
            if name in owner.__dict__:
                if not _is_application_class(owner):
                    return False  # a djust (or Django) class defines it: configuration
                break
        from djust._internal.state.state import StateProperty

        if type(declared) is StateProperty:
            # ``None`` is "not stated": kept automatically. A field that states
            # ``persist`` ("server", "client" or False) is not ours.
            return declared.exposure.persist is None
        kind = type(declared)
        if any(hasattr(kind, hook) for hook in ("__get__", "__set__", "__delete__")):
            return False  # a method, property, component declaration, ...
        return True  # a plain class-level default (``count = 0``)

    def eligible(self, name: Any) -> bool:
        """Whether ``name`` may be saved, and may be put back by a restore."""
        return self.application(name) and not self.sensitive(name)


def eligible_name(view: Any, name: Any) -> bool:
    """The one name rule, for save and restore alike."""
    return _Names(view).eligible(name)


def _candidates(view: Any, names: Optional[_Names] = None) -> Dict[str, Any]:
    """Live values of the attributes the name rule admits (not yet encoded)."""
    from djust._internal.state.state import StateProperty

    if names is None:
        names = _Names(view)
    found: Dict[str, Any] = {}

    def take(name: str, value: Any) -> None:
        if not names.application(name):
            return
        if name in _VIEW_SETUP_NAMES and inspect.ismethod(value) and value.__self__ is view:
            # Not state: Django's ``View.setup()`` sets ``self.head = self.get``
            # on every dispatched view. Any OTHER callable (a class, a partial,
            # an object with ``__call__``, the view's own method kept under
            # another name) is a value the view holds: it goes on to the
            # encoder, which refuses it, so it is reported and the next request
            # mounts again.
            return
        if names.sensitive(name):
            _report(
                view,
                name,
                "sensitive",
                "its name is on the sensitive-field list, and such values are not stored",
                "Read it again in mount() or handle_restore().",
            )
            return
        found[name] = value

    for name, value in list(vars(view).items()):
        # A key that is not a ``str`` is not an attribute name (#4143).
        if type(name) is str and not name.startswith("_"):
            take(name, value)
    # A state() field stores its value under ``_state_<name>``.
    for owner in type(view).__mro__:
        for name, declared in namespace(owner).items():  # #3151
            if type(declared) is not StateProperty or name in found:
                continue
            if getattr_static(type(view), name, _MISSING) is not declared:
                continue  # shadowed by a subclass
            # Read the slot, never the descriptor: reading through it would
            # create the default in ``__dict__``, which change detection would
            # then report as a change made by the turn.
            value = vars(view).get(declared.attr_name or "", _MISSING)
            if value is _MISSING:
                if declared.default_factory is not None:
                    continue  # not created yet: mount() gives the same default
                value = declared.default
            take(name, value)
    return found


def enum_classes(view_class: type) -> frozenset:
    """The enum classes a view's saved state may hold.

    Those the view already references: an attribute of an application class in
    its MRO, or a name in the module that defines one. An enum member is saved
    only if its class is here, and restored only by finding its class here;
    nothing is imported by name.
    """
    facts = _class_facts(view_class)
    if facts is not None and facts.enums is not None:
        return facts.enums
    import enum
    import sys

    found: set = set()
    for cls in view_class.__mro__:
        if not _is_application_class(cls):
            continue
        module = sys.modules.get(cls.__module__)
        scopes = [namespace(cls), namespace(module) if module is not None else {}]
        for scope in scopes:
            for value in scope.values():
                if isinstance(value, type) and issubclass(value, enum.Enum):
                    found.add(value)
    result = frozenset(found)
    if facts is not None:
        facts.enums = result
    return result


# ---------------------------------------------------------------------------
# Projection: whole, or refused
# ---------------------------------------------------------------------------


def _encode(values: Any) -> str:
    return json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(text: str) -> bytes:
    """What stands for an encoding where only equality is asked. A connected
    view keeps these, not second copies of its state (#3998)."""
    return hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest()


def _digests(values: Dict[str, Any]) -> Dict[str, bytes]:
    """Per name, the digest of its encoded value."""
    return {name: _digest(_encode(value)) for name, value in values.items()}


def _object_text(texts: Dict[str, str]) -> str:
    """``_encode(values)`` for a dict of names, built from each value's own
    encoding (``texts``: name -> ``_encode(value)``), so a save encodes each
    value once (#3997). ``json.dumps(sort_keys=True)`` sorts the items by key
    and writes ``key:value`` joined by ``,``; with every key a ``str`` this is
    the same text, character for character."""
    return "{" + ",".join(_encode(name) + ":" + texts[name] for name in sorted(texts)) + "}"


def project_saving_enabled() -> bool:
    """The project's default: on, unless ``DJUST_AUTOMATIC_STATE`` is set to
    anything but ``True``. A value that is not a bool turns saving OFF (and
    system check ``djust.C035`` reports it): a project that set the switch
    wrongly must not have its state written while nobody looks."""
    try:
        from django.conf import settings

        value = getattr(settings, SETTING, True)
    except Exception:  # noqa: BLE001 — settings unavailable: nothing can be saved anyway
        return False
    return value is True


def saving_enabled(view: Any) -> bool:
    """Whether this view's state is saved between requests (#4128).

    The view's ``automatic_state`` class attribute decides when it is set
    (``True`` or ``False``), in either direction over the project's
    ``DJUST_AUTOMATIC_STATE``; ``None`` or absent takes the project's value.
    Any other value turns saving off. Never read from the instance: a handler
    or a restored attribute cannot switch saving on.

    Off means nothing of the view is written to or read from the session by
    this module: no envelope at the page load, none after an event, no
    component state, no changed/deleted record. Declared ``persist="server"``
    fields are another store and are not affected.
    """
    if (
        not isinstance(view, type)
        and VIEW_ATTRIBUTE in getattr(view, "__dict__", ())
        and _first_time(view, "*", "instance-switch")
    ):
        owner = type(view)
        logger.warning(
            "djust: %s.%s sets %s on the instance (in mount() or a handler). That is not "
            "read: the switch is a class attribute, `%s = False` in the class body.",
            owner.__module__,
            owner.__qualname__,
            VIEW_ATTRIBUTE,
            VIEW_ATTRIBUTE,
        )
    value = getattr_static(type(view), VIEW_ATTRIBUTE, None)
    if value is None:
        return project_saving_enabled()
    return value is True


def _forget(view: Any, request: Any) -> None:
    """Saving is off for this view: the state saved for this tab before that
    (with its changed/deleted record) is removed from the session, so it is
    neither read nor left at rest. One write, and only when there is one."""
    if view.__dict__.get("_djust_auto_forgot"):
        return
    view.__dict__["_djust_auto_forgot"] = True  # once per view object
    try:
        store = _store(view, request, create=False)
    except Exception:  # noqa: BLE001 — no usable session or identity: nothing to remove
        return
    if store is None or store.key not in store.session:
        return
    from djust._internal.state.session_merge import save_merged

    entry = store.session[store.key]
    del store.session[store.key]
    save_merged(store.session, store.session.session_key)
    # What a state store (#4132) holds for this tab goes with its index entry.
    _delete_from_store(view, store.session.session_key, [entry])


def _not_saved(view: Any) -> bool:
    """The one gate every entry point of this module asks first."""
    return not saving_enabled(view)


def limits_for(view: Any) -> Tuple[int, int]:
    """``(hard cap, warning threshold)`` in bytes for this view's saved state."""

    def kb(value: Any, default: int) -> int:
        return value if type(value) is int and 0 < value <= 16 * 1024 else default

    maximum, warn = DEFAULT_MAX_KB, DEFAULT_WARN_KB
    try:
        from django.conf import settings

        maximum = kb(getattr(settings, "DJUST_AUTOMATIC_STATE_MAX_KB", None), maximum)
        warn = kb(getattr(settings, "DJUST_AUTOMATIC_STATE_WARN_KB", None), warn)
    except Exception:  # noqa: BLE001 — settings unavailable: the defaults
        logger.debug("djust: settings unavailable; default saved-state limits")
    maximum = kb(getattr_static(type(view), "automatic_state_max_kb", None), maximum)
    return maximum * 1024, min(warn, maximum) * 1024


def _node_limit(maximum: int) -> int:
    """How many values one attribute may hold: a bound on the walk, scaled
    with the byte limit so that a raised ``automatic_state_max_kb`` is the one
    limit an author meets."""
    return max(_MAX_NODES, maximum // 2)


def _refuse(view: Any, name: str, limit: str, maximum: int) -> None:
    from djust._internal.exposure.sessions import StateLimitExceeded

    bounds = StateLimits(
        max_bytes=maximum, max_nodes=min(_node_limit(maximum), 1000000), max_depth=_MAX_DEPTH
    )
    refusal = StateLimitExceeded(name, limit, bounds)
    owner = type(view)
    logger.log(
        logging.ERROR if _debug() else logging.WARNING,
        "djust: %s.%s: %s Keep a large value out of the saved state: load it in "
        "handle_restore() or get_context_data(), or raise automatic_state_max_kb.",
        owner.__module__,
        owner.__qualname__,
        refusal,
    )
    raise refusal


def _model_as_dict(value: Any) -> Any:
    """A model instance as 1.3 saved it: its serialized fields, as a dict."""
    from django.db.models import Model

    from djust.serialization import StateValueError, normalize_django_value

    if not isinstance(value, Model):
        raise StateValueError("a %s cannot be saved" % type(value).__name__)
    return normalize_django_value(value, state_roundtrip=True)


class Projection:
    """A view's saveable state, encoded.

    ``public`` and ``private`` are the encoded attribute values, ``components``
    the encoded state of each component the view holds, by attribute name;
    ``remount`` says something of the view could not be saved, so the next
    request must run ``mount()`` to have it; ``text`` is the canonical
    encoding of all four.
    """

    __slots__ = (
        "public",
        "private",
        "remount",
        "components",
        "text",
        "public_texts",
        "private_texts",
        "public_text",
        "private_text",
        "components_text",
        "names",
    )

    def __init__(
        self,
        public: Dict[str, Any],
        private: Dict[str, Any],
        remount: bool,
        components: Optional[Dict[str, Any]] = None,
        names: Optional["_Names"] = None,
    ) -> None:
        self.public = public
        self.private = private
        self.remount = remount
        self.components = components or {}
        #: The name rule this projection was taken with, for the rest of the
        #: same save (``_present``): built once per save, not three times.
        self.names = names
        # Each value is encoded ONCE (#3997). The per-name digests, the whole
        # text and the envelope's size are all built from these encodings;
        # they used to be three more ``json.dumps`` of the whole state.
        self.public_texts = _texts(public)
        self.private_texts = _texts(private)
        self.public_text = _section_text(public, self.public_texts)
        self.private_text = _section_text(private, self.private_texts)
        self.components_text = _encode(self.components)
        self.text = (
            "["
            + ",".join(
                (self.public_text, self.private_text, _encode(remount), self.components_text)
            )
            + "]"
        )

    def public_digests(self) -> Dict[str, bytes]:
        """``_digests(self.public)``, from the encodings already made."""
        return {name: _digest(text) for name, text in self.public_texts.items()}

    def private_digests(self) -> Dict[str, bytes]:
        """``_digests(self.private)``, from the encodings already made."""
        return {name: _digest(text) for name, text in self.private_texts.items()}


def _texts(values: Dict[str, Any]) -> Dict[str, str]:
    return {name: _encode(value) for name, value in values.items()}


def _section_text(values: Dict[str, Any], texts: Dict[str, str]) -> str:
    """``_encode(values)``: assembled from ``texts`` when every key is a
    ``str`` (always, for a view's names), else encoded whole."""
    if all(type(name) is str for name in values):
        return _object_text(texts)
    return _encode(values)


# ---------------------------------------------------------------------------
# Component state (1.3's ``<key>_components``)
# ---------------------------------------------------------------------------


def _held_components(view: Any) -> Dict[str, Any]:
    """The components a view holds, by attribute name: public instance
    attributes, and the class-level descriptors this view has materialized.
    ADR-034 interactive components (a ``DropdownMenu``, a keyed collection) are
    left out: their state is saved with the view's declared server state, and
    their identity derives from the declaration (#4046, ``_component_state``)."""
    from djust.components._interactive import DropdownMenu
    from djust.components.base import BoundComponent, Component, LiveComponent

    found: Dict[str, Any] = {}
    attrs = [(n, v) for n, v in list(vars(view).items()) if type(n) is str]  # #4143
    held = [(n, v) for n, v in attrs if not n.startswith("_")]
    held += list((vars(view).get("_component_bindings") or {}).items())
    # A class-level component descriptor caches its per-view binding here.
    held += [
        (n[len("_component_") :], v)
        for n, v in attrs
        if n.startswith("_component_") and n != "_component_bindings"
    ]
    for name, value in held:
        if not isinstance(value, (BoundComponent, Component, LiveComponent)):
            continue
        if isinstance(value, DropdownMenu) or getattr(
            type(value), "_djust_component_collection", False
        ):
            continue
        if type(name) is str and _NAME.fullmatch(name):
            found[name] = value
    return found


def _component_values(component: Any) -> Tuple[Any, Dict[str, Any]]:
    """``(where the values live, the values)``: a component's ``state`` (a
    dict, or a typed state object), else its own public attributes, as 1.3's
    ``_extract_component_state`` read them."""
    state = getattr(component, "state", None)
    if isinstance(state, dict):
        # Its identity is the view's to assign, not saved state.
        # Unbound: a field may be named ``items`` (#4134).
        return state, {key: value for key, value in dict.items(state) if key != "component_id"}
    holder = state if state is not None and hasattr(state, "__dict__") else component
    values = {
        key: value
        for key, value in list(vars(holder).items())
        if type(key) is str  # #4143
        and not key.startswith("_")
        and key not in ("template", "template_name", "component_id", "state")
        and not callable(value)
    }
    return holder, values


def _project_components(view: Any, enums: Any) -> Dict[str, Any]:
    from djust.serialization import StateValueError, encode_state_value

    out: Dict[str, Any] = {}
    for name, component in _held_components(view).items():
        encoded: Dict[str, Any] = {}
        for key, value in _component_values(component)[1].items():
            if type(key) is not str:
                continue
            try:
                encoded[key] = encode_state_value(
                    value, max_nodes=_MAX_NODES, max_depth=_MAX_DEPTH, enums=enums
                )
            except StateValueError:
                continue  # 1.3 skipped a value it could not save, silently
        out[name] = encoded
    return out


def _bind_components(view: Any, components: Dict[str, Any]) -> None:
    """Access each saved component name on ``view`` so a class-level
    descriptor binds (the access ``apply_components`` makes)."""
    for name in components or ():
        if type(name) is not str or not _NAME.fullmatch(name):
            continue
        try:
            getattr(view, name, None)
        except Exception:  # noqa: BLE001 — a descriptor that cannot bind yet
            continue


def apply_components(view: Any, components: Dict[str, Any]) -> None:
    """Put saved component state back on the components the view holds now
    (after ``mount()`` rebuilt them, or as a class-level descriptor is
    materialized). A name that is no longer a component is skipped."""
    if not components:
        return
    for name, values in components.items():
        if type(name) is not str or not _NAME.fullmatch(name) or type(values) is not dict:
            continue
        try:
            component = getattr(view, name, None)
        except Exception:  # noqa: BLE001 — a descriptor that cannot bind yet
            continue
        if component is None or name not in _held_components(view):
            continue
        holder, current = _component_values(component)
        for key, value in values.items():
            if type(key) is not str or key.startswith("_") or key in _UNSAFE_KEYS:
                continue
            if isinstance(holder, dict):
                if key in current or type(holder) is dict:
                    holder[key] = value
            elif key in current or not hasattr(type(holder), key):
                try:
                    setattr(holder, key, value)
                except (AttributeError, TypeError):
                    continue


def _private_candidates(view: Any, names: _Names) -> Dict[str, Any]:
    """The ``_private`` attributes ``mount()`` created (``_user_private_keys``,
    recorded right after ``mount()`` as in 1.3, or restored from the store)."""
    recorded = vars(view).get("_user_private_keys") or ()
    return {
        name: vars(view)[name] for name in recorded if name in vars(view) and names.private(name)
    }


def project(view: Any, names: Optional[_Names] = None) -> Projection:
    """The view's saveable state: whole, or refused.

    Raises :class:`~djust._internal.exposure.sessions.StateLimitExceeded` when the state
    is over its limit, naming the largest attribute. An attribute that cannot
    be saved at all is reported (:func:`_report`), left out, and marks the
    projection ``remount``.
    """
    from djust.components.base import LiveComponent
    from djust.serialization import StateValueError, encode_state_value

    maximum, warn = limits_for(view)
    if names is None:
        names = _Names(view)
    enums = enum_classes(type(view))
    remount = False

    def encode(name: str, value: Any, quiet: bool) -> Any:
        nonlocal remount
        try:
            return encode_state_value(
                value,
                max_nodes=_node_limit(maximum),
                max_depth=_MAX_DEPTH,
                enums=enums,
                convert=_model_as_dict,
            )
        except StateValueError as error:
            if error.kind == "structure":
                _refuse(view, name, "structure", maximum)
            remount = True
            # A component is rebuilt by mount(); a private attribute was
            # skipped silently in 1.3 too.
            # ... but a private callable is reported like a public one: it
            # makes every request mount again, which the author should know.
            if (not quiet or callable(value)) and not isinstance(value, LiveComponent):
                _unsaveable(view, name, value, error.reason)
            return _MISSING

    public: Dict[str, Any] = {}
    for name, value in _candidates(view, names).items():
        encoded = encode(name, value, False)
        if encoded is not _MISSING:
            public[name] = encoded
    private: Dict[str, Any] = {}
    for name, value in _private_candidates(view, names).items():
        encoded = encode(name, value, True)
        if encoded is not _MISSING:
            private[name] = encoded
    components = _project_components(view, enums)
    from djust._internal.state.component_state import declares_interactive

    if declares_interactive(type(view)):
        # An interactive collection's members come from mount()'s sync(), and
        # its saved record only goes back over members mount() built (#4046).
        remount = True
    if vars(view).get("_async_tasks"):
        # Work mount() queued has not run (the GET never runs it): the next
        # request runs mount() again so the work exists (1.3's ``__mount_work``).
        remount = True
    hook = getattr(view, "_djust_automatic_state_filter", None)
    if callable(hook):
        # Framework mixins blank what must not be stored (FormMixin: secret
        # form controls). Runs on the encoded copy, never on the live values.
        public = hook(public)
    result = Projection(public, private, remount, components, names)
    try:
        size = len(result.text.encode("utf-8"))
    except UnicodeEncodeError:
        # Only here, never on the common path: a ``str`` holding a lone
        # surrogate encodes as JSON but not as UTF-8 (#4143).
        result = _without_unencodable(view, result)
        size = len(result.text.encode("utf-8"))
    if size > warn or size > maximum:
        both = [*public.items(), *private.items()]
        sizes = sorted(((len(_encode({name: item})), name) for name, item in both), reverse=True)
        if size > maximum:
            _refuse(view, sizes[0][1], "bytes", maximum)
        if _first_time(view, "*", "large"):
            owner = type(view)
            logger.warning(
                "djust: %s.%s keeps %d KB of state between requests (limit %d KB). Largest: %s. "
                "A value that can be loaded again belongs in handle_restore() or "
                "get_context_data().",
                owner.__module__,
                owner.__qualname__,
                size // 1024,
                maximum // 1024,
                ", ".join("%s %d KB" % (name, bytes_ // 1024) for bytes_, name in sizes[:3]),
            )
    return result


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _without_unencodable(view: Any, result: Projection) -> Projection:
    """``result`` without the values whose encoding is not valid UTF-8 (a
    ``str`` holding a lone surrogate, as a value or a dictionary key, at any
    depth), each left out like any other value the save cannot hold (#4143): a
    public one is reported once by name (never its value), a private one and a
    component's are skipped quietly as in 1.3, and the next request runs
    ``mount()`` again."""
    public: Dict[str, Any] = {}
    for name, value in result.public.items():
        if _encodable(result.public_texts[name]):
            public[name] = value
        else:
            _report(
                view,
                name,
                "type",
                "a str holding a lone surrogate (not valid UTF-8) cannot be saved",
                _FIX,
            )
    private = {
        name: value
        for name, value in result.private.items()
        if _encodable(result.private_texts[name])
    }
    components = {
        name: {key: item for key, item in values.items() if _encodable(_encode({key: item}))}
        for name, values in result.components.items()
    }
    return Projection(public, private, True, components, result.names)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

_ENVELOPE = frozenset(
    {
        "version",
        "binding",
        "created",
        "expires",
        "values",
        "private",
        "remount",
        "components",
        "changed",
        "deleted",
        "page",
        "bytes",
        "url",
    }
)
#: The same with the tab's turn serial (#4164 item 1). An envelope written
#: before the serial existed reads as serial 0.
_ENVELOPE_SERIAL = _ENVELOPE | {"serial"}

#: The turn serial of the state a view holds (shown on the page), and of the
#: state its store holds (#4164 item 1). Replies carry the first; a reconnect
#: that restores a lower serial than its page showed tells the page so.
_SERIAL = "_djust_turn_serial"
_SAVED_SERIAL = "_djust_saved_serial"


def _int(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def turn_serial(view: Any) -> Optional[int]:
    """The turn serial of the state ``view`` holds, or None when its state is
    not saved (nothing to compare a reconnect with)."""
    if _not_saved(view):
        return None
    return _int(view.__dict__.get(_SERIAL))


def note_unsaved_change(view: Any) -> None:
    """A turn changed ``view`` and its save was deferred: the state it shows
    is one serial past what any save wrote (several deferred turns share one
    serial; it counts states the store may lack, not turns)."""
    current = _int(view.__dict__.get(_SERIAL))
    if current == _int(view.__dict__.get(_SAVED_SERIAL)):
        view.__dict__[_SERIAL] = current + 1


def _serial_owed(view: Any) -> bool:
    """Whether the page was shown a serial no save has written yet: the next
    save writes even when the state compares equal to the stored one, so the
    store's serial catches up."""
    return _int(view.__dict__.get(_SERIAL)) > _int(view.__dict__.get(_SAVED_SERIAL))


class _Store:
    """The session, key and binding of one view's envelope."""

    __slots__ = ("session", "key", "binding", "max_age", "page", "tab", "user", "tenant")

    def __init__(
        self,
        session: Any,
        key: str,
        binding: str,
        max_age: int,
        page: str,
        tab: str = "",
        user: str = "",
        tenant: str = "",
    ) -> None:
        self.session = session
        self.key = key
        self.binding = binding
        self.max_age = max_age
        self.page = page  # the view class and route, shared by its tabs
        # For a state store's key (#4132): the tab, and the caller in the clear.
        self.tab = tab
        self.user = user
        self.tenant = tenant

    def state_key(self) -> Any:
        """The key a state store keeps this view's state under (#4132)."""
        from djust.state_store import StateKey

        return StateKey(
            str(self.session.session_key), self.binding, self.page, self.tab, self.user, self.tenant
        )


#: A tab id: minted by the page GET, sent back by the page's client. It only
#: selects one of the states inside the caller's own session, so it needs no
#: signature: the envelope stays bound to the session, user, tenant and route.
_TAB = re.compile(r"[A-Za-z0-9_-]{8,64}\Z", re.ASCII)
#: Tab states kept per session, view and route; the oldest goes first. A page
#: load mints a new tab, so this is also how many reloads' states can linger
#: until they expire.
MAX_TABS = 8
TAB_HEADER = "X-Djust-Tab"
TAB_META = "djust-tab"


_HEAD_END = re.compile(r"</head\s*>", re.IGNORECASE)
_HTML_START = re.compile(r"""<html(?:\s(?:[^>"']|"[^"]*"|'[^']*')*)?>""", re.IGNORECASE)
_DOCTYPE = re.compile(r"\s*<!doctype[^>]*>", re.IGNORECASE)


def page_with_tab(html: str, tab: str) -> str:
    """The page with its tab id in a ``<meta name="djust-tab">``, where the
    client reads it (``document.head``)."""
    if not tab_id(tab):
        return html
    meta = '<meta name="%s" content="%s">' % (TAB_META, tab)
    found = _HEAD_END.search(html)
    if found is not None:
        at = found.start()
    else:
        # No <head>: right after <html>, else after the doctype, else in
        # front. The browser's parser puts a leading <meta> in the head it
        # creates. Never before a doctype, which would mean quirks mode.
        found = _HTML_START.search(html) or _DOCTYPE.search(html)
        at = found.end() if found is not None else 0
    return html[:at] + meta + html[at:]


def new_tab_id() -> str:
    """A fresh tab id for a page load."""
    import secrets

    return secrets.token_urlsafe(12)


def tab_id(value: Any) -> str:
    """A tab id a client sent, or ``""`` when it sent none or sent anything
    that is not one. ``""`` selects nothing: no state is read or saved."""
    return value if type(value) is str and _TAB.fullmatch(value) else ""


def _page_key(view: Any, binding_view: str) -> str:
    view_class = type(view)
    owner = "%s.%s" % (view_class.__module__, view_class.__qualname__)
    identity = json.dumps([owner, binding_view], separators=(",", ":")).encode()
    return hashlib.sha256(identity).hexdigest()


def _store(view: Any, request: Any, *, create: bool) -> Optional[_Store]:
    """Where this view's saved state lives, or None when it cannot be kept.

    One state per tab: the key is the view class, the route and the tab id the
    page load was given (``view._djust_tab``). Without a tab id nothing is read
    or saved, so a request can never be handed another tab's state."""
    tab = tab_id(vars(view).get("_djust_tab"))
    if not tab:
        return None
    from djust._internal.exposure.sessions import (
        request_binding,
        server_state_max_age,
        session_store_supported,
    )

    session = getattr(request, "session", None)
    if session is None or not session_store_supported(type(session)):
        # A cookie session is readable by the browser; a store that is not one
        # of Django's server-side stores (or a subclass) is not known to keep
        # its data on the server. Nothing is written (system check ``djust.C034``).
        if _first_time(view, "*", "session"):
            logger.warning(
                "djust: view state is not saved between requests: this request's session "
                "store (%s) is not a server-side store djust knows. Use the db, cached_db, "
                "cache or file engine or a subclass of one, or set %s = False to say that "
                "nothing is to be saved.",
                "none" if session is None else getattr(type(session), "__module__", "<unknown>"),
                SETTING,
            )
        return None
    if not session.session_key:
        if not create:
            return None
        session.create()
    try:
        binding = request_binding(request)
        max_age = server_state_max_age()
    except ExposureError:
        if _first_time(view, "*", "identity"):
            logger.warning(
                "djust: view state is not saved between requests: the request has no "
                "usable identity (AuthenticationMiddleware)."
            )
        return None
    if session.session_key != binding.session:
        return None
    page = _page_key(view, binding.view)
    key = _KEY_PREFIX + hashlib.sha256((page + "|" + tab).encode()).hexdigest()
    return _Store(session, key, binding.digest, max_age, page, tab, binding.user, binding.tenant)


# ---------------------------------------------------------------------------
# A state store (#4132): the session keeps an index entry, the store the bytes
# ---------------------------------------------------------------------------

#: An index entry: what the session holds per tab when a state store is
#: configured. No values. ``store`` names the store class, so an entry written
#: for another store (or a state kept in the session itself) is never taken
#: for this store's; ``stamp`` names the one write the session vouches for.
_INDEX = frozenset(
    {
        "store",
        "binding",
        "page",
        "tab",
        "user",
        "tenant",
        "created",
        "expires",
        "bytes",
        "stamp",
    }
)
#: The payload a store is given: the envelope, the key it was written for and
#: the stamp of its index entry.
_PAYLOAD = frozenset({"for", "stamp", "state"})
STORE_STEP = "state_store"


def _state_store() -> Any:
    """The project's state store, or None: the state rests in the session."""
    from djust.state_store import configured_store

    return configured_store()


def _kept_in_session(state_store: Any) -> bool:
    from djust.state_store import SessionKeptStore

    return isinstance(state_store, SessionKeptStore)


def _index_keys(state_store: Any) -> frozenset:
    return _INDEX | {"sealed"} if _kept_in_session(state_store) else _INDEX


def _is_index_entry(entry: Any, state_store: Any) -> bool:
    """Whether ``entry`` is a well-formed index entry of this store."""
    from djust.state_store import store_tag

    return (
        type(entry) is dict
        and set(entry) == _index_keys(state_store)
        and entry["store"] == store_tag(state_store)
        and all(
            type(entry[name]) is str and entry[name]
            for name in ("binding", "page", "tab", "user", "tenant", "stamp")
        )
        and type(entry["bytes"]) is int
        and entry["bytes"] >= 0
    )


def _index_entry(store: _Store, envelope: Dict[str, Any], state_store: Any) -> Tuple[dict, bytes]:
    """``(the session's index entry, the bytes for the store)``."""
    import secrets

    from djust.state_store import store_tag

    stamp = secrets.token_urlsafe(12)
    key = store.state_key()
    payload = _encode({"for": key.id, "stamp": stamp, "state": envelope}).encode("utf-8")
    entry = {
        "store": store_tag(state_store),
        "binding": store.binding,
        "page": store.page,
        "tab": store.tab,
        "user": store.user,
        "tenant": store.tenant,
        "created": envelope["created"],
        "expires": envelope["expires"],
        # The size the per-view limit is measured in (the encoded state, as
        # without a store), not the stored or sealed size: the tab cap and the
        # budgets then evict at the same state sizes with or without a store.
        "bytes": envelope["bytes"],
        "stamp": stamp,
    }
    return entry, payload


def _store_call(view: Any, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """One call into a state store, as a ``"state_store"`` step of the
    project's ``sync_turn_wrapper``: an application that opens a caller-scoped
    transaction per sync step has it around the store's query too.

    ``view`` is None for ``djust clear`` / ``djust stats``: the wrapper is then
    called with ``view=None`` and ``turn=None``."""
    from djust.sync_turn import run_sync_step

    return run_sync_step(view, STORE_STEP, fn, *args, **kwargs)


def _log_store_failure(view: Any, exc: BaseException, level: str, what: str, *args: Any) -> None:
    """Report a state store's failure without a value.

    ``what`` (and ``args``) name the view class and the consequence only. The
    cause follows: the exception's own text where the view allows exception
    details (``log_failure_for`` decides) or the error is djust's own
    configuration message, else only its type.
    """
    from djust._internal.exposure.diagnostics import exception_details_allowed_for, log_failure_for
    from djust.state_store import StateStoreConfigurationError

    owners = (view,) if view is not None else ()
    if isinstance(exc, StateStoreConfigurationError):
        # Framework-authored and value-free: the operator needs the reason.
        getattr(logger, level)(what + " Cause: %s", *args, str(exc))
    elif exception_details_allowed_for(owners):
        log_failure_for(logger, owners, exc, what + " Cause: %s", *args, exc, level=level)
    else:
        getattr(logger, level)(
            what + " Cause: %s (its message is withheld: the view restricts diagnostics).",
            *args,
            type(exc).__name__,
        )


class _Pending:
    """A store write staged by :func:`stage`, run by :func:`write_pending`."""

    __slots__ = ("state_store", "store", "payload", "expires", "removed", "fence")

    def __init__(
        self,
        state_store: Any,
        store: _Store,
        payload: bytes,
        expires: int,
        removed: list,
        fence: Optional[Tuple[str, str]] = None,
    ) -> None:
        self.state_store = state_store
        self.store = store
        self.payload = payload
        self.expires = expires
        self.removed = removed
        # (holder record key, token) to check against the session's holder
        # record before the store is written (None: not checked).
        self.fence = fence


class _StagedForStore:
    """The undo :func:`stage` returns when a store write is still owed: called
    like any undo, and carrying the write for :func:`write_pending`."""

    __slots__ = ("_undo", "pending", "_session", "_removed")

    def __init__(self, undo: Callable[[], None], pending: _Pending) -> None:
        self._undo = undo
        self.pending: Optional[_Pending] = pending
        self._session = pending.store.session
        self._removed = list(pending.removed)

    def __call__(self) -> None:
        """Take the staged write back. The index entries it evicted go back
        too, while their bytes are still in the store: a save that was refused
        or failed must not leave rows in the store that no index entry names
        (nothing would ever delete them), nor forget another tab's state."""
        owed, self.pending = self.pending, None
        self._undo()
        if owed is not None:
            # Put back as an undo, never as a write: this object's copy of an
            # evicted tab's entry may be older than what the stored session
            # holds now (that tab saved, or dropped its entry, meanwhile), and
            # a recorded write would store the old entry over it.
            from djust._internal.state.session_merge import put_back_unrecorded

            for key, entry in self._removed:
                put_back_unrecorded(self._session, key, entry)


def _store_failed(
    view: Any, store: _Store, exc: BaseException, page_load: bool
) -> Optional[Callable[[], None]]:
    """A state store could not take this view's state.

    The response is served. Nothing of the view is left for this tab to read
    back (its index entry is dropped), so the next request or reconnect starts
    from ``mount()``: never an older state shown as the current one. An event's
    failure is an ERROR, a page load's a WARNING; neither logs a value or the
    store's exception text for a view that restricts diagnostics.

    With ``DJUST_STATE_STORE_STRICT`` an event is refused instead
    (:class:`~djust.state_store.StateStoreError`); a page load is still served.

    Returns an undo when the session dict was changed (the caller flushes).
    """
    from djust.state_store import StateStoreError, strict

    owner = type(view)
    refuse = strict() and not page_load
    if not page_load or _first_time(view, "*", "store-save"):
        _log_store_failure(
            view,
            exc,
            "warning" if page_load else "error",
            "djust: the state store could not save the state of %s.%s. %s",
            owner.__module__,
            owner.__qualname__,
            "The event is refused (DJUST_STATE_STORE_STRICT)."
            if refuse
            else "The response is served; the view starts from mount() on its next request.",
        )
    if refuse:
        raise StateStoreError("The state store could not save the view's state") from None
    session = store.session
    previous = session.get(store.key, _MISSING)
    basis = _basis(view)
    if basis is not None:
        # Whatever is saved next is written, changed or not.
        view.__dict__["_djust_auto_basis"] = _Basis(
            basis.stored,
            None,
            basis.public,
            basis.private,
            basis.changed,
            basis.deleted,
            basis.rollback,
            basis.names,
        )
    if previous is _MISSING:
        return None
    del session[store.key]

    def undo() -> None:
        session[store.key] = previous

    return undo


def write_pending(view: Any, staged: Any, *, page_load: bool = False) -> None:
    """Run the store write :func:`stage` prepared, before the session flush.
    ``staged`` is what :func:`stage` returned (nothing is owed for any other).

    Store first, index second: a crash between the two leaves bytes in the
    store that no index entry vouches for (they read as nothing saved and
    expire), never an index entry vouching for bytes that are not there.
    States evicted from the index are deleted from the store afterwards; a
    store that fails to delete does not stop the save.
    """
    if type(staged) is not _StagedForStore or staged.pending is None:
        return
    pending, staged.pending = staged.pending, None
    store, state_store = pending.store, pending.state_store
    if pending.fence is not None:
        _check_fence_before_store(view, staged, pending)
    try:
        _store_call(
            view, state_store.save, store.state_key(), pending.payload, expires=pending.expires
        )
    except Exception as exc:  # noqa: BLE001 — the store's failure, whatever it is
        staged.pending = pending
        staged()  # the index entry back, and those this write evicted
        _store_failed(view, store, exc, page_load)
        return
    _delete_from_store(view, store.session.session_key, [entry for _key, entry in pending.removed])


def _check_fence_before_store(view: Any, staged: "_StagedForStore", pending: _Pending) -> None:
    """The holder fence, for a state store (design: save frequency).

    The store is written before the session's index entry, so the merge's
    fence would come too late: a holder that was superseded would already
    have replaced the newer holder's bytes, which that holder's index stamp
    then refuses (its state is lost). Here the session's holder record is
    read fresh, and a writer that is not the current holder is refused before
    the store is touched. One session read, only for a socket holder of a view
    whose saves may be deferred. Not atomic with the store write: a claim
    between the two still loses to the merge, which then keeps the newer
    index entry.
    """
    from djust._internal.state.late_save import _stored_session
    from djust._internal.state.session_merge import holder_refuses, put_back_unrecorded

    holder, token = pending.fence  # type: ignore[misc]
    store = pending.store
    session = store.session
    fresh = _stored_session(type(session), session.session_key)
    stored = fresh if isinstance(fresh, dict) else {}
    if not holder_refuses(stored.get(holder), token):
        return
    # Nothing of ours was written: the live session takes what is stored back
    # (unrecorded), and the entries this save evicted go back too.
    staged._undo()
    for key in (store.key, holder):
        _take_stored(session, key, stored)
    for key, removed in pending.removed:
        put_back_unrecorded(session, key, removed)
    _supersede(view)
    from djust.state_store import StateSuperseded

    raise StateSuperseded("A newer holder claimed this state")


def _take_stored(session: Any, key: str, stored: Dict[str, Any]) -> None:
    """The live session holds what the store holds under ``key``, unrecorded."""
    from djust._internal.state.session_merge import TrackedSessionData, put_back_unrecorded

    if key in stored:
        put_back_unrecorded(session, key, stored[key])
        return
    data = getattr(session, "_session_cache", None)
    if type(data) is TrackedSessionData:
        data.discard_unrecorded(key)


def _delete_from_store(view: Any, session_key: Any, entries: Any) -> None:
    """Delete from the state store what these dropped index entries point at.
    Never raises: the index entries are gone, so nothing reads the bytes."""
    state_store = _state_store()
    if state_store is None or _kept_in_session(state_store) or not session_key:
        return
    from djust.state_store import StateKey

    keys = [
        StateKey(
            str(session_key),
            entry["binding"],
            entry["page"],
            entry["tab"],
            entry["user"],
            entry["tenant"],
        )
        for entry in entries
        if _is_index_entry(entry, state_store)
    ]
    if not keys:
        return
    try:
        _store_call(view, state_store.delete, keys)
    except Exception as exc:  # noqa: BLE001 — the store's failure, whatever it is
        _log_store_failure(
            view,
            exc,
            "warning",
            "djust: the state store could not delete %d view state(s) that were removed "
            "from a session. They are no longer read, and expire in the store.",
            len(keys),
        )


def _drop_foreign_entries(session: Any, own_key: str, state_store: Any) -> int:
    """With a state store configured, remove from the session dict every saved
    view state that is not an index entry of that store: an envelope written
    in the clear before the store was named (any tab's), or another store's
    index entry. Nothing reads them any more, and a project that named a store
    asked for view content not to rest in the session. Returns how many went.

    ``own_key`` is left for the caller (it is about to be written, or read)."""
    dropped = 0
    for key in list(session.keys()):
        if type(key) is not str or not key.startswith(_KEY_PREFIX) or key == own_key:
            continue
        if not _is_index_entry(session.get(key), state_store):
            del session[key]
            dropped += 1
    return dropped


def _purge_foreign_entries(view: Any, store: _Store) -> None:
    """A tab's first contact after a state store was named (a read): what
    :func:`_drop_foreign_entries` removes, and this tab's own entry when it is
    one of those, written through at once. One write, and only when there is
    something to remove; once per view object (as :func:`_forget`)."""
    state_store = _state_store()
    if state_store is None or view.__dict__.get("_djust_auto_purged"):
        return
    view.__dict__["_djust_auto_purged"] = True
    session = store.session
    dropped = _drop_foreign_entries(session, store.key, state_store)
    own = session.get(store.key, _MISSING)
    if own is not _MISSING and not _is_index_entry(own, state_store):
        del session[store.key]
        dropped += 1
    if dropped:
        from djust._internal.state.session_merge import save_merged

        save_merged(session, session.session_key)


def _stored_envelope(view: Any, store: _Store) -> Any:
    """The envelope stored for this view, from wherever it is kept.

    With no state store: the session entry, as always. With one (#4132): the
    session's index entry must be this store's and unexpired; the store's
    bytes must then name this very key (binding, page and tab) and carry the
    index entry's stamp. Anything else is nothing stored. What comes back still
    goes through every check of :func:`_read`.

    The binding, page and tab the index entry records are not compared here:
    they exist to rebuild the key of an evicted state for ``delete``. The
    bytes name the key they were written for, and that is what is checked.
    """
    entry = store.session.get(store.key)
    state_store = _state_store()
    if state_store is None:
        return entry
    if not _is_index_entry(entry, state_store):
        return None
    if type(entry["expires"]) is not int or entry["expires"] <= int(time.time()):
        # Expired: the envelope check would refuse it too, after a store call
        # for nothing. This is the one thing the index entry decides alone.
        return None
    key = store.state_key()
    try:
        if _kept_in_session(state_store):
            payload = state_store.open(key, entry["sealed"])
        else:
            payload = _store_call(view, state_store.load, key)
    except Exception as exc:  # noqa: BLE001 — the store's failure, whatever it is
        if _first_time(view, "*", "store-load"):
            owner = type(view)
            _log_store_failure(
                view,
                exc,
                "warning",
                "djust: the state store could not load the state of %s.%s. "
                "The view starts from mount().",
                owner.__module__,
                owner.__qualname__,
            )
        return None
    wrapper: Any = None
    if isinstance(payload, (bytes, bytearray, memoryview)):
        try:
            wrapper = json.loads(bytes(payload).decode("utf-8"))
        except (ValueError, RecursionError):
            # ValueError covers UnicodeDecodeError; RecursionError is what a
            # deeply nested document raises (``b"[" * 200000``).
            wrapper = None
    elif payload is not None:
        if _first_time(view, "*", "store-type"):
            owner = type(view)
            logger.warning(
                "djust: the state store returned a %s for %s.%s. load() (or open()) must "
                "return bytes, or None when it holds nothing; the view starts from mount().",
                type(payload).__name__,
                owner.__module__,
                owner.__qualname__,
            )
        return None
    if (
        type(wrapper) is not dict
        or set(wrapper) != _PAYLOAD
        or wrapper["for"] != key.id
        or wrapper["stamp"] != entry["stamp"]
    ):
        if _first_time(view, "*", "store-refused"):
            owner = type(view)
            logger.warning(
                "djust: what the state store holds for %s.%s was refused (nothing there, a "
                "wrong or rotated-out key, altered bytes, or bytes written for another "
                "session, user, tenant, route or tab); the view starts from mount().",
                owner.__module__,
                owner.__qualname__,
            )
        return None
    return wrapper["state"]


class Saved:
    """What the store holds for a view: decoded values, the names a handler
    changed since ``mount()``, and whether ``mount()`` must run before they are
    put back."""

    __slots__ = (
        "public",
        "private",
        "remount",
        "components",
        "changed",
        "deleted",
        "raw",
        "text",
        "created",
        "url",
        "serial",
    )

    def __init__(
        self,
        public: Dict[str, Any],
        private: Dict[str, Any],
        remount: bool,
        components: Dict[str, Any],
        changed: frozenset,
        deleted: frozenset,
        raw: Tuple[Dict[str, Any], Dict[str, Any]],
        text: str,
        created: int,
        url: Optional[str] = None,
        serial: int = 0,
    ) -> None:
        self.serial = serial  # the turn serial of the stored state (#4164)
        self.url = url  # the query the state was saved under, canonical
        self.public = public
        self.private = private
        self.remount = remount
        self.components = components
        self.changed = changed
        self.deleted = deleted  # names a handler removed from the view
        self.raw = raw  # the encoded public and private values, as stored
        self.text = text
        self.created = created


def _read(view: Any, store: _Store) -> Optional[Saved]:
    """The stored state this view may take back.

    Anything that is not a current envelope for this session, user, tenant and
    route reads as nothing stored. Names are checked again with the save's own
    rule, and one that is now a method or property of the class is skipped (as
    1.3's ``restore_public_state`` skipped it).
    """
    from djust.serialization import StateValueError, decode_state_roundtrip

    envelope = _stored_envelope(view, store)
    if type(envelope) is not dict or set(envelope) not in (_ENVELOPE, _ENVELOPE_SERIAL):
        return None
    created, expires = envelope["created"], envelope["expires"]
    public, private = envelope["values"], envelope["private"]
    components, changed = envelope["components"], envelope["changed"]
    deleted = envelope["deleted"]
    now = int(time.time())
    if (
        type(envelope["version"]) is not int
        or envelope["version"] != _VERSION
        or type(envelope["binding"]) is not str
        or envelope["binding"] != store.binding
        or type(created) is not int
        or type(expires) is not int
        or created < 0
        or not 0 < expires - created <= 86400
        or now >= min(expires, created + store.max_age)
        or type(public) is not dict
        or type(private) is not dict
        or type(components) is not dict
        or type(changed) is not list
        or type(deleted) is not list
        or type(envelope["bytes"]) is not int
        or type(envelope["remount"]) is not bool
    ):
        return None
    from djust._internal.exposure.sessions import written_in_the_future

    if written_in_the_future(created, now, "saved view state"):
        return None
    names = _Names(view)
    enums = enum_classes(type(view))
    kept_public = {name: item for name, item in public.items() if names.eligible(name)}
    kept_private = {name: item for name, item in private.items() if names.private(name)}
    try:
        return Saved(
            {
                name: decode_state_roundtrip(item, enums=enums, strict=True)
                for name, item in kept_public.items()
            },
            {
                name: decode_state_roundtrip(item, enums=enums, strict=True)
                for name, item in kept_private.items()
            },
            envelope["remount"],
            {
                name: decode_state_roundtrip(item, enums=enums, strict=True)
                for name, item in components.items()
                if type(item) is dict
            },
            frozenset(name for name in changed if type(name) is str),
            frozenset(name for name in deleted if names.eligible(name) or names.private(name)),
            (kept_public, kept_private),
            _encode([public, private, envelope["remount"], components]),
            created,
            envelope["url"] if type(envelope["url"]) is str else None,
            _int(envelope.get("serial")),
        )
    except StateValueError:
        logger.warning("djust: stored view state could not be restored and was discarded")
        return None


class _Basis:
    """What a view's next save is compared with, and what a refused turn goes
    back to.

    Held by every connected view, so it holds one encoding and digests, never
    a second copy of the values (#3998):

    ``stored`` / ``created``: the digest of the encoding the store holds (or
    the view held when its mount sequence finished) and when it was written; a
    save equal to it is skipped. ``public`` / ``private``: per name, the digest
    of the encoded value at that point. ``changed``: the names a handler, or a
    later lifecycle step, has changed since ``mount()``. A save adds every name
    whose digest differs from this basis, and the record is stored with the
    state; a page GET starts it empty again. ``rollback``: the encoding of the
    view at that point (a ``Projection.text``, compressed when it is long),
    decoded only when a refused turn is rolled back.
    """

    __slots__ = (
        "stored",
        "created",
        "public",
        "private",
        "changed",
        "deleted",
        "rollback",
        "names",
    )

    def __init__(
        self,
        stored: bytes,
        created: Optional[int],
        public: Dict[str, bytes],
        private: Dict[str, bytes],
        changed: frozenset,
        deleted: frozenset,
        rollback: Any,
        names: Optional[frozenset] = None,
    ) -> None:
        self.stored = stored
        self.created = created
        self.public = public
        self.private = private
        self.changed = changed
        self.deleted = deleted
        self.rollback = rollback
        # Every application attribute the view had then, saveable or not
        # (None: read from the store, where that is not known).
        self.names = names

    def values(self) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        """The encoded public, private and component values to roll back to."""
        text = self.rollback
        if type(text) is bytes:
            text = zlib.decompress(text).decode("utf-8")
        public, private, _remount, components = json.loads(text)
        return public, private, components


#: A rollback encoding longer than this is kept compressed: a list page's
#: state is rows that repeat their keys, and every open socket holds one.
_ROLLBACK_PLAIN = 2048


def _rollback(text: str) -> Any:
    if len(text) <= _ROLLBACK_PLAIN:
        return text
    return zlib.compress(text.encode("utf-8"), 1)


def _present(view: Any, names: Optional[_Names] = None) -> frozenset:
    """The application attributes a view has now, public and private, whatever
    their values. ``names``: the save's own name rule, when it has one."""
    if names is None:
        names = _Names(view)
    # A framework attribute is neither (both rules refuse it first thing), so
    # only the others are asked: a connected view holds ~60 of them (#3997).
    return frozenset(
        name
        for name in vars(view).keys() - names.framework
        if names.application(name) or names.private(name)
    )


def _basis(view: Any) -> Optional[_Basis]:
    basis = view.__dict__.get("_djust_auto_basis")
    return basis if isinstance(basis, _Basis) else None


#: The holder record of a tab: ``{"token": ..., "expires": ...}`` under this
#: prefix and the tab's own hash (design: save frequency).
_HOLDER_PREFIX = "_djust_hold_"
#: Holder records kept per session; the oldest go first. Dropping one can
#: only refuse a writer (its token is no longer the holder's), never let an
#: older one through.
MAX_HOLDERS = 4 * MAX_TABS


#: Where a fallback request's claim on its tab waits for a save that changes
#: the stored state (:func:`_hold`, :func:`stage`).
_PENDING_CLAIM = "_djust_auto_pending_claim"


def holder_key(store: "_Store") -> str:
    return _HOLDER_PREFIX + store.key[len(_KEY_PREFIX) :]


def _holder_token(view: Any) -> Optional[str]:
    """The token of the tab this view holds as a socket holder, or None."""
    token = view.__dict__.get("_djust_auto_holder")
    return token if type(token) is str else None


def _fence(session: Any, key: str, holder: str, token: Optional[str]) -> None:
    """Have the next merged save write ``key`` only while ``token`` holds the
    tab (None: not checked). A session that is not tracked is saved whole and
    checked by nothing."""
    from djust._internal.state.session_merge import TrackedSessionData

    data = getattr(session, "_session_cache", None)
    if type(data) is TrackedSessionData:
        data.fence(key, holder, token)


def _holder_record(token: str, max_age: int) -> Dict[str, Any]:
    return {"token": token, "expires": int(time.time()) + max_age}


def _prune_holders(session: Any, keep: str) -> None:
    """Drop expired holder records, and the oldest past :data:`MAX_HOLDERS`."""
    now = int(time.time())
    records = []
    for key in list(session.keys()):
        if type(key) is not str or not key.startswith(_HOLDER_PREFIX) or key == keep:
            continue
        record = session.get(key)
        expires = record.get("expires") if type(record) is dict else None
        if type(expires) is not int or expires <= now:
            del session[key]
            continue
        records.append((expires, key))
    records.sort(reverse=True)
    for _expires, key in records[MAX_HOLDERS - 1 :]:
        del session[key]


def _supersede(view: Any) -> None:
    """This view lost its tab's state to a newer holder: it never writes it
    again (every later save of it is refused, :func:`stage`)."""
    if not view.__dict__.get("_djust_auto_superseded"):
        owner = type(view)
        logger.info(
            "djust: a newer connection or request holds the saved state of this tab of "
            "%s.%s; this one stops saving it.",
            owner.__module__,
            owner.__qualname__,
        )
    view.__dict__["_djust_auto_superseded"] = True


def _hold(view: Any, store: _Store, *, socket: bool, write: bool) -> None:
    """Take the tab, when this view's saves may be deferred (design: save
    frequency): a new holder record (a random token) in the session.

    Every taker records one, found state or not: a socket that restores the
    tab, one that starts from ``mount()`` because nothing (or nothing
    readable) is stored, and an HTTP fallback request. ``write``: save it now
    (a restoring socket mount, which makes no save of its own); otherwise it
    rides on the save the mount or request makes anyway.

    Only a socket holds a token afterwards (``socket``): it keeps the view and
    may write after its last turn. A fallback request takes the tab (so an
    older socket is fenced out) but writes within its own request, as before,
    and is not fenced against another fallback request. It takes it only when
    its save changes the stored state (#4164 item 2): a request that changes
    nothing renders the stored state and leaves the tab to its socket.

    The rule (:func:`djust._internal.state.session_merge.holder_refuses`): a socket's save
    is refused only when a DIFFERENT, unexpired token is stored. No record
    means the writer is the holder: it writes and records its token again.

    ==============================================  ===========================
    Case                                            Older socket A's late write
    ==============================================  ===========================
    B restores the tab (socket, or a fallback       refused (B's token stored)
    request that changes the state)
    B is a fallback request that changes nothing    accepted (B records nothing)
    B starts from ``mount()``, nothing stored       refused: B records a token
    (the finding-1 bypass)                          too
    A's state evicted / cleared / expired, then B   refused (B's token stored)
    takes the tab
    A's record wiped (a plain Django request        accepted: A is the holder,
    saved its whole old session), nobody else       re-records its token
    A's record wiped AFTER B took the tab           accepted (residual: needs a
                                                    takeover and a wipe inside
                                                    one interval; the wipe
                                                    usually removed B's state)
    A idle past the lifetime (its record expired)   accepted, record refreshed
    B's record expired (B idle past the lifetime)   accepted (an expired record
                                                    only lets others through)
    A is the oldest of 33 tabs (record dropped)     accepted, re-recorded
    two fresh sockets A then B                      A refused (last taker holds)
    a page's first socket A and a duplicate B of    the first of them to save
    that page (both first connections, no record    holds; the other is refused
    stored yet; #4401: neither writes at mount)
    a fallback request after A that changes the     A refused; the fallback
    state                                           itself is never refused
    A superseded, then its record is wiped          refused: A's in-memory
                                                    superseded flag wins
    ==============================================  ===========================
    """
    import secrets

    from djust._internal.state import save_policy as _save_policy
    from djust._internal.state.session_merge import save_merged, track_session

    view.__dict__.pop("_djust_auto_holder", None)
    view.__dict__.pop(_PENDING_CLAIM, None)
    if not _save_policy.holder_claims(view):
        return
    session = store.session
    if not track_session(session):
        return  # saved whole: nothing to fence with
    token = secrets.token_urlsafe(12)
    key = holder_key(store)
    if not socket:
        # A fallback request takes the tab only by saving a CHANGED state
        # (#4164 item 2): one that changes nothing renders what is stored and
        # must not fence out a socket holding newer, unsaved changes, whose
        # flush would otherwise be refused. :func:`stage` records the claim.
        view.__dict__[_PENDING_CLAIM] = (key, _holder_record(token, store.max_age))
        return
    session[key] = _holder_record(token, store.max_age)
    _prune_holders(session, key)
    if write:
        save_merged(session, session.session_key)
    view.__dict__["_djust_auto_holder"] = token


#: Set by the socket mount (``runtime``) on a page's first connection: not a
#: reconnect, no turn serial sent back, not a view mounted beside the page
#: view. The page GET saved the state it restores moments earlier (#4401).
FIRST_PAGE_MOUNT = "_djust_first_page_mount"


def _first_holder(view: Any, store: _Store) -> bool:
    """Whether this socket mount may leave its holder record to its first save
    instead of writing it now (#4401).

    Only a page's first connection (:data:`FIRST_PAGE_MOUNT`), and only while
    no holder record of the tab is stored: no other connection has restored
    or saved this tab, so none can be fenced out by the write. The record
    rides on this socket's first save, which the holder rule
    (:func:`djust._internal.state.session_merge.holder_refuses`) still checks: when another
    connection recorded its own token first (a duplicated browser tab opening
    the same page), that save is refused and this view stops saving the tab.
    So the first of them to save holds the tab, where the last to connect
    held it; a reconnect, or any mount once a record is stored, still writes
    its record at once.
    """
    if not view.__dict__.pop(FIRST_PAGE_MOUNT, False):
        return False
    return holder_key(store) not in store.session


def _record_pending_claim(view: Any, session: Any, changed: bool) -> None:
    """A fallback request's claim on its tab (:func:`_hold`), recorded with
    the first of its saves that changes the stored state; a request whose
    saves change nothing records none."""
    if not changed:
        return
    claim = view.__dict__.pop(_PENDING_CLAIM, None)
    if claim is None:
        return
    key, record = claim
    session[key] = record
    _prune_holders(session, key)


def saved(view: Any, request: Any, *, socket: bool = False) -> Optional[Saved]:
    """What the store holds for this view, before deciding whether to mount.

    Records it as the view's basis, so a save that would write the same thing
    is skipped.
    """
    if _not_saved(view):
        _forget(view, request)
        return None
    store = _store(view, request, create=False)
    if store is not None:
        _purge_foreign_entries(view, store)
    found = _read(view, store) if store is not None else None
    if store is not None:
        # A restoring socket mount makes no save of its own: its record is
        # written now. Otherwise the record rides on the save that follows
        # (the socket mount's with nothing stored, the fallback request's).
        # So does the record of a page's first socket while no connection has
        # recorded one for the tab yet (#4401): see ``_hold``.
        write = socket and found is not None
        if write and _first_holder(view, store):
            write = False
        _hold(view, store, socket=socket, write=write)
    view.__dict__.pop(FIRST_PAGE_MOUNT, None)
    # The query the state was saved under, for ``note_url`` to compare with.
    view.__dict__["_djust_auto_saved_url"] = found.url if found is not None else None
    # The turn serial carries on from the stored state (#4164 item 1).
    serial = found.serial if found is not None else 0
    view.__dict__[_SERIAL] = view.__dict__[_SAVED_SERIAL] = serial
    if found is not None:
        view.__dict__["_djust_auto_basis"] = _Basis(
            _digest(found.text),
            found.created,
            _digests(found.raw[0]),
            _digests(found.raw[1]),
            found.changed,
            found.deleted,
            _rollback(found.text),
        )
    elif store is not None and any(
        type(other) is dict and other.get("page") == store.page
        for key, other in list(store.session.items())
        if type(key) is str
        and key.startswith(_KEY_PREFIX)
        # With a state store (#4132) this tab's own index entry is not a sign
        # of eviction: what the store returned for it was reported already.
        and (key != store.key or _state_store() is None)
    ):
        # A well-formed tab id with no state of its own, while other tabs of
        # this page have one: this tab's state expired or was evicted.
        owner = type(view)
        route = str(getattr(request, "path", ""))[:200].replace("\n", " ").replace("\r", " ")
        # Once per view class and route per process, as the other reports are:
        # a client can send any number of well-formed ids.
        if _first_time(view, route, "evicted"):
            logger.warning(
                "djust: no saved state for this tab of %s.%s at %s (expired, or evicted "
                "past the limit of tab states kept per page); the view starts from mount().",
                owner.__module__,
                owner.__qualname__,
                route,
            )
    return found


def apply_private(view: Any, private: Dict[str, Any]) -> None:
    """Put saved ``_private`` attributes back (names already validated)."""
    for name, value in private.items():
        view.__dict__[name] = value
    recorded = set(vars(view).get("_user_private_keys") or ())
    view.__dict__["_user_private_keys"] = recorded | set(private)


def load(view: Any, request: Any) -> Optional[Dict[str, Any]]:
    """After ``mount()`` has run (the socket mount, the over-limit rollback):
    the stored public values to put back, or None. Private attributes and
    component state are put back here.

    Only what a handler changed goes back (``Saved.changed``): a value
    ``mount()`` computed and no handler touched stays as this ``mount()`` built
    it (a permission flag read from the user is fresh).
    """
    settled = _basis(view)
    first = settled is None
    if settled is not None:
        # The over-limit rollback (#4095): back to what this view held when
        # its mount sequence finished, or at its last save, whichever is later
        # (kept in memory). Not to the store: after a socket mount the store
        # may still hold the page GET's mount()-computed values, which this
        # connection's mount() has since replaced (a revoked permission flag).
        then_public, then_private, then_components = settled.values()
        restored = put_back(
            view,
            _decoded(view, then_public),
            _decoded(view, then_private),
            _decoded(view, then_components),
            over_mount=True,
        )
        if settled.names is not None:
            # What the refused handler ADDED goes too: left on the view, an
            # oversized new attribute would refuse every later save, and a
            # small one would be saved by the next event though its turn was
            # refused.
            for name in _present(view) - settled.names:
                vars(view).pop(name, None)
        return restored
    found = saved(view, request, socket=True)
    if found is None:
        if first:
            # A mount with nothing stored (a socket opened without the page
            # GET that normally saves): save what mount() built, so the first
            # refused change has a saved state to go back to (#4095).
            from djust._internal.exposure.sessions import StateLimitExceeded
            from djust._internal.state.session_merge import save_merged

            try:
                # Never creates a session here: a socket cannot hand the
                # browser a new session cookie.
                staged = stage(view, request, create=False, page_load=True)
                if staged is not None:
                    write_pending(view, staged, page_load=True)
                    save_merged(request.session, request.session.session_key)
            except StateLimitExceeded:
                return None  # reported; refused again at the first save
        return None
    # Whether putting it back changes the view mount() just built. When it
    # does not, nothing is applied, and the page the browser holds already
    # shows the view's state, so the first event may answer with patches
    # (#1977).
    try:
        # A class-level component descriptor is materialized on first access,
        # which a socket mount has not made yet, while the page GET that saved
        # the state had rendered it: bind the saved ones first, as
        # ``apply_components`` below does, or every view declaring a component
        # compares unequal and its first event answers with the whole page.
        _bind_components(view, found.components)
        mine = project(view)
        same = mine.components == _encoded_components(found, mine) and all(
            found.raw[0].get(name, _MISSING) == mine.public.get(name, _MISSING)
            if name in found.raw[0]
            else found.raw[1].get(name, _MISSING) == mine.private.get(name, _MISSING)
            for name in found.changed
            if name in found.raw[0] or name in found.raw[1]
        )
    except (ExposureError, ValueError):
        same = False
    view.__dict__["_djust_auto_restore_same"] = same
    public = put_back(
        view,
        found.public,
        found.private,
        found.components,
        over_mount=True,
        changed=found.changed,
        deleted=found.deleted,
    )
    # The socket mount calls handle_params() after this restore (the URL wins
    # over a declared field, #3624); what was put back here goes on again after
    # it (``reapply``), so the hook's defaults do not reset what a handler set.
    view.__dict__["_djust_auto_reapply"] = (public, found.private, found.changed)
    return public


def _decoded(view: Any, values: Dict[str, Any]) -> Dict[str, Any]:
    from djust.serialization import decode_state_roundtrip

    enums = enum_classes(type(view))
    return {
        name: decode_state_roundtrip(item, enums=enums, strict=True)
        for name, item in values.items()
    }


def _encoded_components(found: Saved, mine: Projection) -> Dict[str, Any]:
    """The stored component state as it would be encoded now, for comparing."""
    from djust.serialization import encode_state_value

    try:
        return {
            name: {key: encode_state_value(value) for key, value in values.items()}
            for name, values in found.components.items()
        }
    except ValueError:
        return {"": None}  # not comparable: treat as different


def reapply(view: Any) -> Dict[str, Any]:
    """After ``handle_params()`` on a mount that restored: the public values
    to assign again (private ones are assigned here). Used once."""
    pending = view.__dict__.get("_djust_auto_reapply")
    view.__dict__["_djust_auto_reapply"] = None
    if not pending:
        return {}
    public, private, changed = pending
    return put_back(view, public, private, {}, over_mount=True, changed=changed)


def finish_mount(view: Any) -> None:
    """The end of a socket mount: what the restore put back goes on again over
    ``handle_params()``'s defaults, unless the URL changed since the state was
    saved (:func:`url_changed`), and the view is settled (:func:`settle`)."""
    from djust.security import safe_setattr

    declared = view.__dict__.get("_djust_auto_reapply_declared")
    view.__dict__["_djust_auto_reapply_declared"] = None
    if url_changed(view):
        view.__dict__["_djust_auto_reapply"] = None  # handle_params() has the last word
    else:
        again = reapply(view)
        if declared and url_unchanged(view):
            # Declared persist="server" fields follow the same rule: at the
            # URL they were saved under, the saved value wins over the hook's.
            again = {**again, **declared}
        for key, value in again.items():
            safe_setattr(view, key, value, allow_private=False, raise_on_blocked=True)
    settle(view)


# ---------------------------------------------------------------------------
# The URL: saved state wins while it is the same, handle_params() when it changed
# ---------------------------------------------------------------------------


def canonical_params(params: Any) -> str:
    """A query's parameters in one canonical form, so that two spellings of
    the same query compare equal: parsed values, sorted by key.
    No query and an empty query are the same (``"[]"``).

    A repeated key (``?a=1&a=2``) counts by ALL its values, in order: every
    transport hands ``handle_params()`` the list (#4125), so ``?a=1&a=2`` and
    ``?a=3&a=2`` are two URLs. A key given once compares as before (one pair).
    The sort is by key only and stable, so the order of a key's values counts."""
    pairs = []
    try:
        lists = params.lists() if hasattr(params, "lists") else None
        items = lists if lists is not None else dict(params or {}).items()
        for key, value in items:
            values = value if isinstance(value, (list, tuple)) else [value]
            for item in values:
                pairs.append((str(key), "" if item is None else str(item)))
    except Exception:  # noqa: BLE001 — not a mapping: no parameters
        pairs = []
    return json.dumps(sorted(pairs, key=lambda pair: pair[0]), separators=(",", ":"))


def note_url(view: Any, params: Any) -> None:
    """``handle_params()`` is about to read ``params``: remember them as the
    view's URL (saved with its state), and whether they differ from the URL the
    restored state was saved under.

    The rule (#4107): while the URL is the one the state was saved under, the
    saved state wins over what ``handle_params()`` assigns (a handler-set tab
    survives the hook's default). When the URL changed, ``handle_params()``
    wins for what it assigns (``?page=3`` shows page 3); everything it does not
    assign keeps its restored value.
    """
    if _not_saved(view):
        return
    now = canonical_params(params)
    saved_under = view.__dict__.get("_djust_auto_saved_url")
    view.__dict__["_djust_auto_url_changed"] = saved_under is not None and saved_under != now
    view.__dict__["_djust_auto_url"] = now


def note_patched_url(view: Any, params: Any) -> None:
    """A handler called ``live_patch(params=...)``: the page's URL is now that
    one, so the state this turn saves is saved under it."""
    if not _not_saved(view):
        view.__dict__["_djust_auto_url"] = canonical_params(params)


def url_unchanged(view: Any) -> bool:
    """Whether ``handle_params()`` just read the very URL the restored state
    was saved under. False when that URL is not known (nothing was restored)."""
    saved_under = view.__dict__.get("_djust_auto_saved_url")
    return saved_under is not None and saved_under == view.__dict__.get("_djust_auto_url")


def url_changed(view: Any) -> bool:
    """Whether the URL ``handle_params()`` just read differs from the one the
    restored state was saved under."""
    return bool(view.__dict__.get("_djust_auto_url_changed"))


def put_back(
    view: Any,
    public: Dict[str, Any],
    private: Dict[str, Any],
    components: Dict[str, Any],
    *,
    over_mount: bool,
    changed: Optional[frozenset] = None,
    deleted: frozenset = frozenset(),
) -> Dict[str, Any]:
    """The ONE place that decides which saved values go back on a view.

    Returns the public values for the caller to assign; assigns the private
    attributes and the component state itself.

    ``changed`` (the socket mount): only these names go back, the ones a
    handler changed since ``mount()``; everything else stays as this
    ``mount()`` built it. None (the HTTP fallback) puts every saved value back,
    as 1.3 did: there the view is rebuilt from its saved state.

    ``over_mount``: ``mount()`` has just run on this view, so it holds live
    objects: a saved value is never put over a live model instance, which was
    saved only as a dict of its fields.

    A rule that restores less (one tab's state) belongs here and in
    :func:`_store`'s key, nowhere else.
    """
    if changed is not None:
        public = {name: value for name, value in public.items() if name in changed}
        private = {name: value for name, value in private.items() if name in changed}
    if over_mount:
        from djust.live_view import _holds_model

        live = vars(view)
        public = {
            name: value
            for name, value in public.items()
            if not _holds_model(_live_value(view, name))
        }
        private = {
            name: value for name, value in private.items() if not _holds_model(live.get(name))
        }
    apply_private(view, private)
    apply_components(view, components)
    if over_mount:
        # What a handler removed (``del self.draft``) stays removed after the
        # mount() that just set it again. The names were validated on read.
        for name in deleted:
            vars(view).pop(name, None)
    return public


def _live_value(view: Any, name: str) -> Any:
    """The view's current value for a public name, without creating a
    ``state()`` default."""
    live = vars(view)
    if name in live:
        return live[name]
    return live.get("_state_" + name)


def settle(view: Any) -> None:
    """The mount sequence is over (``mount()`` or the rebuild, the restore,
    ``handle_params()``): what the view holds NOW is what the next handler
    starts from. A save records as changed every name that differs from it.

    Called by the socket mount and the fallback POST before the event. A page
    GET does not call it: its save starts the record empty.
    """
    if _not_saved(view):
        return
    basis = _basis(view)
    try:
        state = project(view)
    except ExposureError:
        return  # over its limit: reported; the first save refuses
    now_digest = _digest(state.text)
    view.__dict__["_djust_auto_basis"] = _Basis(
        # The store's own encoding, so that a turn which changes nothing is not
        # written; the per-name digests and the rollback are the view's.
        now_digest if basis is None or basis.created is None else basis.stored,
        None if basis is None else basis.created,
        state.public_digests(),
        state.private_digests(),
        frozenset() if basis is None else basis.changed,
        frozenset() if basis is None else basis.deleted,
        _rollback(state.text),
        _present(view, state.names),
    )
    view.__dict__["_djust_auto_settled"] = now_digest


def _still_fresh(basis: _Basis, now: int) -> bool:
    """Stored less than half a lifetime ago. Past that the unchanged state is
    rewritten, so an active page's state does not expire."""
    if basis.created is None:
        return False
    from djust._internal.exposure.sessions import server_state_max_age

    try:
        max_age = server_state_max_age()
    except ExposureError:
        return True
    return bool(now - basis.created < max_age // 2)


def turn_changed_state(view: Any) -> bool:
    """For a turn whose save is deferred (design: save frequency): whether
    the view now holds something its next save must write. Consumes the
    turn's change hint, as :func:`stage` would have.

    True when the turn changed a saved attribute, when that is not known (no
    hint: pushes, background results, ticks), and when the stored state is
    past half its lifetime (:func:`_still_fresh`), so a live page's state
    does not expire under it. No walk, no encode: the flush projects once.
    """
    if _not_saved(view):
        return False
    hint = view.__dict__.get("_djust_auto_changed")
    view.__dict__["_djust_auto_changed"] = None
    if hint is None or hint:
        return True
    basis = _basis(view)
    return basis is None or not _still_fresh(basis, int(time.time()))


def stage(
    view: Any, request: Any, *, create: bool = True, page_load: bool = False
) -> Optional[Callable[[], None]]:
    """Put the view's current state in the session dict, unflushed.

    With a state store configured (#4132) the session dict gets the index
    entry and the caller runs :func:`write_pending` before it flushes: the
    store is written first, the index second. ``page_load``: this save is a
    page load's, not an event's (a store failure is then never a refusal).

    Returns an undo for the caller to run if the save it is part of is
    refused, or None when nothing needed writing. The caller flushes the
    session (``save_merged``): one write for declared and automatic state.
    Raises ``StateLimitExceeded`` before touching the session when the state
    is over its limit: nothing is ever saved in part.

    Cost (``unchanged_save_skip``): when the turn's change detection found
    nothing changed (``_djust_auto_changed``, set by the runtime from the
    snapshots it takes anyway), nothing is walked. Otherwise the state is
    encoded once, and written only when the encoding differs from what the
    view held when its mount sequence finished or last saved.
    """
    if _not_saved(view):
        return None
    if view.__dict__.get("_djust_auto_superseded"):
        from djust.state_store import StateSuperseded

        # Another holder claimed this tab's state: nothing of this view may
        # replace it, changed or not (``_hold``).
        raise StateSuperseded("A newer holder claimed this state")
    hint = view.__dict__.get("_djust_auto_changed")
    if hint is not None:
        view.__dict__["_djust_auto_changed"] = None  # one turn's answer, used once
    basis = _basis(view)
    skip = _per_turn.on("unchanged_save_skip")
    now = int(time.time())
    owed = _serial_owed(view)
    if skip and basis is not None and hint is not None and not hint and not owed:
        if _still_fresh(basis, now):
            return None
    state = project(view)
    settled = view.__dict__.get("_djust_auto_settled")
    now_digest = _digest(state.text)
    unchanged = basis is not None and now_digest in (basis.stored, settled)
    if skip and basis is not None and unchanged and _still_fresh(basis, now) and not owed:
        return None
    store = _store(view, request, create=create)
    if store is None:
        return None
    # The names a handler (or a later lifecycle step) changed since mount():
    # those already recorded, and every name whose value differs from the
    # basis. With no basis (the page GET's save, a mount with nothing stored)
    # the record starts empty.
    changed: frozenset = frozenset()
    now_public, now_private = state.public_digests(), state.private_digests()
    if basis is not None:
        changed = basis.changed | frozenset(
            name
            for now_values, then_values in (
                (now_public, basis.public),
                (now_private, basis.private),
            )
            for name, value in now_values.items()
            if then_values.get(name, _MISSING) != value
        )
    # What a handler removed from the view: a name the basis held that the
    # view no longer has at all (not one that merely stopped being saveable).
    deleted: frozenset = frozenset()
    if basis is not None:
        live = vars(view)
        gone = {
            name
            for then_values in (basis.public, basis.private)
            for name in then_values
            if name not in live and "_state_" + name not in live
        }
        deleted = frozenset(
            name
            for name in basis.deleted | gone
            if name not in live and "_state_" + name not in live
        )
        changed = changed | gone
    envelope = {
        "version": _VERSION,
        "binding": store.binding,
        "created": now,
        "expires": now + store.max_age,
        "values": state.public,
        "private": state.private,
        "remount": state.remount,
        "components": state.components,
        "changed": sorted(changed),
        "deleted": sorted(deleted),
        "page": store.page,
        "bytes": len(state.text.encode("utf-8")),
        # The query string the view last read (``note_url``), canonical; None
        # when handle_params() never ran on it.
        "url": view.__dict__.get("_djust_auto_url"),
        # The turn serial of this state (#4164 item 1): the one the page was
        # shown, or the next one when this save is the turn's own.
        "serial": 0,
    }
    previous_serials = (view.__dict__.get(_SERIAL), view.__dict__.get(_SAVED_SERIAL))
    serial = _int(previous_serials[0])
    if not unchanged and not owed:
        serial += 1
    envelope["serial"] = serial
    view.__dict__[_SERIAL] = view.__dict__[_SAVED_SERIAL] = serial
    session = store.session
    previous = session.get(store.key, _MISSING)
    previous_basis = view.__dict__.get("_djust_auto_basis")
    previous_settled = settled
    state_store = _state_store()
    removed: Optional[list] = None
    payload = b""
    if state_store is None:
        session[store.key] = envelope
    else:
        # The store holds the envelope; the session holds an index entry with
        # no values (#4132).
        _drop_foreign_entries(session, store.key, state_store)
        entry, payload = _index_entry(store, envelope, state_store)
        if _kept_in_session(state_store):
            try:
                sealed = state_store.seal(store.state_key(), payload)
                if type(sealed) is not str:
                    raise TypeError("seal() must return text")
            except Exception as exc:  # noqa: BLE001 — the store's failure, whatever it is
                return _store_failed(view, store, exc, page_load)
            entry["sealed"] = sealed
        session[store.key] = entry
        removed = []
    _evict_old_tabs(session, store, limits_for(view)[0], now, removed)
    # The holder fence (design: save frequency). A socket holder's save is
    # refused only when another taker's token is stored, and it records its
    # own token again, refreshing its lifetime (whatever was stored). A page
    # load starts a tab (its id is new) and records nothing: a record it left
    # behind could be put back by a plain Django request's whole-session save
    # and refuse the tab's only holder.
    token = _holder_token(view)
    holder = holder_key(store)
    _record_pending_claim(view, session, changed=not unchanged and not page_load)
    if token is not None and not page_load:
        session[holder] = _holder_record(token, store.max_age)
        _fence(session, store.key, holder, token)
    else:
        _fence(session, store.key, holder, None)
    view.__dict__["_djust_auto_basis"] = _Basis(
        now_digest,
        now,
        now_public,
        now_private,
        changed,
        deleted,
        _rollback(state.text),
        _present(view, state.names),
    )
    view.__dict__["_djust_auto_settled"] = None
    view.__dict__["_djust_auto_bytes"] = _envelope_length(envelope, state)

    def undo() -> None:
        if previous is _MISSING:
            session.pop(store.key, None)
        else:
            session[store.key] = previous
        view.__dict__["_djust_auto_basis"] = previous_basis
        view.__dict__["_djust_auto_settled"] = previous_settled
        view.__dict__[_SERIAL], view.__dict__[_SAVED_SERIAL] = previous_serials

    if state_store is not None and not _kept_in_session(state_store):
        # The store write this save still owes (``write_pending``). It rides
        # on the undo the caller holds, never on the view: a save that is
        # still being written must not have it taken by the next turn's.
        fence = (holder, token) if token is not None and not page_load else None
        return _StagedForStore(
            undo,
            _Pending(state_store, store, payload, envelope["expires"], removed or [], fence),
        )
    return undo


def _envelope_length(envelope: Dict[str, Any], state: Projection) -> int:
    """``len(_encode(envelope))``, without encoding the state a second time
    (#3997). The envelope is encoded with a one-character stand-in for each of
    its three state sections, and each stand-in is replaced, in length, by the
    section's text, which ``_encode`` would have written in its place."""
    sections = {
        "values": state.public_text,
        "private": state.private_text,
        "components": state.components_text,
    }
    skeleton = dict(envelope)
    for key in sections:
        skeleton[key] = 0
    return len(_encode(skeleton)) + sum(len(text) - 1 for text in sections.values())


#: What every saved view state of one session may add up to: twice the default
#: per-view limit. Past it the oldest states go, whatever page they belong to.
SESSION_BUDGET_KB = 2 * DEFAULT_MAX_KB


def _held_in_session(entry: Any, size: int) -> int:
    """What one saved state adds to the SESSION, for the session budget.

    A state sealed into its session entry (#4132) takes its sealed size there,
    about 1.4 times the encoded state; the session budget exists to bound what
    the session store is asked to hold, so that is what it counts. The
    per-view limit and the tabs of one page keep counting the encoded state
    (``size``), with or without a store."""
    sealed = entry.get("sealed") if type(entry) is dict else None
    return len(sealed) if type(sealed) is str else size


def _evict_old_tabs(
    session: Any, store: _Store, maximum: int, now: int, removed: Optional[list] = None
) -> None:
    """Bound what the session holds, at every write. The state just written
    is never removed.

    * Expired states, of any page, are dropped.
    * The tab states of this view and route: at most :data:`MAX_TABS`, and
      together at most this view's size limit (``automatic_state_max_kb``),
      so a page's reloads and tabs cannot multiply its limit. Oldest first.
    * All saved view states of the session together: at most
      :data:`SESSION_BUDGET_KB`, counted as the session holds them
      (:func:`_held_in_session`). Oldest first, whatever page they belong to.

    ``removed``: a list that receives ``(key, entry)`` for each entry dropped,
    for the caller to delete from a state store, or to put back (#4132).
    """
    mine = session.get(store.key) or {}
    written = mine.get("bytes", 0) if type(mine) is dict else 0
    others = []
    for key in list(session.keys()):
        if type(key) is not str or not key.startswith(_KEY_PREFIX) or key == store.key:
            continue
        envelope = session.get(key)
        if type(envelope) is not dict:
            continue
        created, expires = envelope.get("created"), envelope.get("expires")
        if type(expires) is not int or expires <= now:
            del session[key]
            if removed is not None:
                removed.append((key, envelope))
            continue
        size = envelope.get("bytes")
        size = size if type(size) is int and size >= 0 else 0
        others.append(
            (
                created if type(created) is int else 0,
                key,
                size,
                envelope.get("page") == store.page,
                _held_in_session(envelope, size),
            )
        )
    others.sort(reverse=True)  # newest first: keep while the budgets allow
    page_count, page_bytes = 1, written
    total = _held_in_session(mine, written)
    for _created, key, size, same_page, held in others:
        over_page = same_page and (page_count + 1 > MAX_TABS or page_bytes + size > maximum)
        if over_page or total + held > SESSION_BUDGET_KB * 1024:
            if removed is not None:
                removed.append((key, session.get(key)))
            del session[key]
            continue
        total += held
        if same_page:
            page_count += 1
            page_bytes += size


# ---------------------------------------------------------------------------
# Inspecting and clearing saved view state (``djust stats`` / ``djust clear``, #4087)
# ---------------------------------------------------------------------------

#: Session keys that hold saved view state: the automatic envelope of a view,
#: the declared ``persist="server"`` envelope, and the child-slot index.
SAVED_STATE_PREFIXES = (_KEY_PREFIX, "_djust_explicit_")


def _is_lazy_child_key(key: Any) -> bool:
    """A lazy child's saved state, ``liveview_<path>__lazy__<view id>``: written by
    djust 1.3 / 2.0 pre-releases; nothing writes them now. It carries no expiry
    of its own, so ``djust clear --all`` is what removes one."""
    return isinstance(key, str) and key.startswith("liveview_") and "__lazy__" in key


def saved_state_keys(session: Any, *, lazy: bool = True) -> list:
    """The keys of one session that hold saved view state. ``lazy=False``
    leaves out the lazy-child entries written by djust 1.3 / 2.0 pre-releases
    (nothing writes them now)."""
    return sorted(
        key
        for key in session.keys()
        if isinstance(key, str)
        and (key.startswith(SAVED_STATE_PREFIXES) or (lazy and _is_lazy_child_key(key)))
    )


def saved_state_stats(session: Any) -> Dict[str, int]:
    """How many saved-state entries one session holds, and their encoded size."""
    keys = saved_state_keys(session)
    size = 0
    for key in keys:
        try:
            size += len(json.dumps(session[key], separators=(",", ":"), ensure_ascii=False))
        except (TypeError, ValueError):
            continue
    stats = {"entries": len(keys), "bytes": size}
    state_store = _state_store()
    if state_store is not None and not _kept_in_session(state_store):
        # What the index entries say the store holds for this session (#4132).
        stats["store_bytes"] = sum(
            entry["bytes"]
            for entry in (session[key] for key in keys)
            if _is_index_entry(entry, state_store)
        )
    return stats


class StoreCallFailed(Exception):
    """A state-store call made for ``djust clear`` / ``djust stats`` failed
    (in the store, or in the ``sync_turn_wrapper`` around it). Nothing was
    removed from the session it was made for."""


def _cli_store_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """``fn(*args, **kwargs)`` inside the ``sync_turn_wrapper``, for the CLI.

    The result is the one ``fn`` returned, kept from inside the wrapped call:
    what the wrapper's own step returns is not used, so ``djust clear`` and
    ``djust stats`` print nothing but the store's own figures. A failure is
    reported by its exception TYPE only: a store's or a wrapper's message may
    carry what it was handed (a key, a connection string), and the CLI prints
    it.
    """
    result: Dict[str, Any] = {}

    def call() -> None:
        result["value"] = fn(*args, **kwargs)

    try:
        _store_call(None, call)
    except Exception as exc:  # noqa: BLE001 — the store's or the wrapper's failure
        raise StoreCallFailed(type(exc).__name__) from exc
    return result.get("value")


def _cli_delete_from_store(session: Any, entries: list) -> None:
    """Delete from the state store what these index entries point at, BEFORE
    they leave the session: a delete that fails raises
    :class:`StoreCallFailed`, and the entries stay, still naming their rows."""
    state_store = _state_store()
    if state_store is None or _kept_in_session(state_store) or not session.session_key:
        return
    from djust.state_store import StateKey

    keys = [
        StateKey(
            str(session.session_key),
            entry["binding"],
            entry["page"],
            entry["tab"],
            entry["user"],
            entry["tenant"],
        )
        for entry in entries
        if _is_index_entry(entry, state_store)
    ]
    if keys:
        _cli_store_call(state_store.delete, keys)


def clear_saved_state(session: Any) -> int:
    """Remove every saved view state from one session and save it; the count removed.

    The session's other keys (the login, the application's own) are left alone.
    With a state store, the states are deleted from it first; if that fails
    (:class:`StoreCallFailed`) the session is left as it was.
    """
    keys = saved_state_keys(session)
    _cli_delete_from_store(session, [session[key] for key in keys])
    for key in keys:
        del session[key]
    if keys:
        session.save()
    return len(keys)


def clear_expired_saved_state(session: Any, now: Optional[int] = None) -> int:
    """Remove the saved view states of one session that have expired; the count removed.

    An entry whose ``expires`` is not a time in the future is expired (a state
    no reader would take back). Other keys are left alone (``djust clear``).
    """
    now = int(time.time()) if now is None else now
    expired = []
    # A lazy child's entry records no expiry: it goes with ``--all`` only.
    for key in saved_state_keys(session, lazy=False):
        envelope = session[key]
        expires = envelope.get("expires") if type(envelope) is dict else None
        if type(expires) is not int or expires <= now:
            expired.append(key)
    _cli_delete_from_store(session, [session[key] for key in expired])
    for key in expired:
        del session[key]
    if expired:
        session.save()
    return len(expired)


def database_sessions_with_saved_state() -> Any:
    """Every stored session that holds saved view state, for the ``db`` and
    ``cached_db`` engines (the only ones Django can enumerate).

    Yields a loaded ``SessionStore`` per session; pass it to
    :func:`saved_state_stats` or :func:`clear_saved_state`. Yields nothing for
    an engine that cannot list its sessions.
    """
    from importlib import import_module

    from django.conf import settings

    from djust._internal.exposure.sessions import CachedDBSession, DBSession

    store = getattr(import_module(settings.SESSION_ENGINE), "SessionStore", None)
    if store is None or not issubclass(store, (DBSession, CachedDBSession)):
        return
    model = store.get_model_class()
    for session_key in model.objects.values_list("session_key", flat=True).iterator():
        session = store(session_key)
        if saved_state_keys(session):
            yield session
