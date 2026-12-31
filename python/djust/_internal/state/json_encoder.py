"""Part of ``djust.serialization``."""

from __future__ import annotations

from typing import Any
from typing import Callable
from decimal import Decimal
from typing import Dict
from typing import FrozenSet
from decimal import InvalidOperation
from typing import List
from typing import Optional
from uuid import UUID
from typing import Union
from django.core.serializers.json import DjangoJSONEncoder as _DjangoJSONEncoder
from djust._class_snapshot import attribute_names
from typing import cast
from datetime import date
from datetime import datetime
import functools
import json
import logging
import math
from django.db import models
from djust._class_snapshot import namespace
import threading
from datetime import time
from datetime import timedelta

logger = logging.getLogger("djust.serialization")

# Sensitive-field denylist (finding #19 / CWE-200 / CWE-359).
#
# When a Django Model instance is assigned to a *public* (non-``_``) LiveView
# attribute, every concrete field is auto-serialized and sent to the client.
# Without a denylist this leaks ``password`` hashes, privilege flags, and PII
# the moment a developer writes the very natural ``self.user = request.user``.
#
# ``_ALWAYS_EXCLUDED_FIELDS`` is the secure-by-default floor for the
# *auto-serialization* paths — the full model dump, the JIT empty-paths
# fallback, the state snapshot, and get_state — where a whole Model is
# serialized without the developer naming any field. On those paths these names
# are dropped regardless of settings AND regardless of a per-model
# ``djust_serializable_fields`` allowlist (#1868: the floor is UNCONDITIONAL —
# an allowlist may only NARROW the serialized set, never re-expose a floor
# field). The ONLY way to re-include a floor field is the deliberate, loudly
# named per-model ``djust_serialize_sensitive_fields`` opt-out — a developer
# must explicitly take ownership of shipping ``password``/privilege flags.
# Since #2685 it ALSO covers a template that *explicitly* references a field:
# ``{{ user.password }}`` flows through the compiled JIT serializer (and, for a
# QuerySet, through Rust's ``serialize_object_with_paths``), and both now
# consult this floor via ``optimization/codegen.py::emittable_names`` (the name
# rules, then the column-TYPE floor below it) before emitting a name. Naming a field in a template is not consent to ship a
# password hash — the value renders as ``string_if_invalid`` (empty) instead.
# The match is name-EXACT: it covers ``password`` but not a ``get_password()``
# accessor or a differently-named ``@property`` — use ``DJUST_SENSITIVE_FIELDS``
# / per-model ``djust_exclude_fields`` for those.
# ``DJUST_SENSITIVE_FIELDS`` (settings) is UNIONED with this floor for
# project-wide additions. Per-model ``djust_exclude_fields`` (denylist) and
# ``djust_serializable_fields`` (allowlist) give developers field-level control;
# a model-level ``to_dict()`` is the full opt-out (developer takes ownership of
# what ships to the client).
#
# The floor covers Django's auth model: the ``password`` hash plus the privilege
# flags (``is_superuser``/``is_staff``) — all explicitly called out in finding
# #19 as leaked to the browser via ``self.user = request.user``.
_ALWAYS_EXCLUDED_FIELDS = frozenset({"password", "is_superuser", "is_staff"})

# Sensitive / expensive model METHODS that eager serialization never emits
# (``_add_safe_model_methods``) — and that the template sidecar proxy
# (``_SidecarModelProxy``, #1986) must also refuse, so the serialization floor
# holds on the lazy getattr path too. ``get_session_auth_hash`` leaks a
# session-security value; the ``get_*_permissions`` family and the
# ``get_next_by_``/``get_previous_by_`` prefixes cause N+1 queries. Shared by
# both the eager and sidecar paths so the two can't drift (#1646).
_SENSITIVE_MODEL_METHODS = frozenset(
    {
        "get_all_permissions",
        "get_user_permissions",
        "get_group_permissions",
        "get_session_auth_hash",
        "get_deferred_fields",
    }
)
_SENSITIVE_MODEL_METHOD_PREFIXES = ("get_next_by_", "get_previous_by_")


def _sensitive_field_types() -> frozenset:
    """Configured field-CLASS names to exclude from serialization (#1987).

    Reads ``DJUST_CONFIG['sensitive_field_types']`` — a list of Django field
    class names (matched anywhere in a field's MRO). Empty by default.
    """
    try:
        # Read on every call (never memoized: a stale answer here fails OPEN), so it must be cheap:
        # `peek` does not copy the value it is about to freeze. Imported here because the backend's
        # import must not load the config (#2559).
        from djust.config import config

        vals = config.peek("sensitive_field_types")
    except Exception:  # pragma: no cover - misconfigured
        return frozenset()
    if not vals:
        return frozenset()
    try:
        return frozenset(vals)
    except TypeError:  # pragma: no cover - misconfigured
        return frozenset()


# Field classes the encrypted-NAME heuristic has already logged, so the DEBUG
# breadcrumb fires once per class rather than once per render (the eager loop
# re-checks every field on every re-render / WebSocket event).
_HEURISTIC_TYPE_DROP_WARNED: set = set()


def _warn_heuristic_type_drop(field_cls: type) -> None:
    """One-shot DEBUG breadcrumb when the #1987 encrypted-name HEURISTIC drops a
    field type (not the unconditional ``BinaryField`` rule, not explicit
    ``sensitive_field_types`` config). Makes a false-positive drop diagnosable
    instead of a silent vanish (#1987 review M1)."""
    if field_cls in _HEURISTIC_TYPE_DROP_WARNED:
        return
    _HEURISTIC_TYPE_DROP_WARNED.add(field_cls)
    logger.debug(
        "Field type %s dropped from client serialization by the #1987 "
        "encrypted-field name heuristic (its class name contains "
        "'encrypted'/'fernet'). If this field is NOT sensitive, add it to "
        "DJUST_CONFIG['sensitive_field_types'] intentionally, rename the "
        "class, or precompute a serializable value in get_context_data().",
        field_cls.__name__,
    )


# TYPE-floor verdict memo. The verdict is a pure function of the field's
# CLASS and the configured sensitive-type names — never of instance state —
# and the eager path calls the authority once per field per serialized model
# (a chat-sized render is thousands of calls per event, each walking the MRO
# with casefold scans). Keyed by (field class, configured frozenset) so a
# ``DJUST_CONFIG['sensitive_field_types']`` mutation lands on a NEW key and
# can never be served a stale verdict. Field classes are finite per process,
# so the unbounded dict is safe.
_FIELD_TYPE_EXCLUSION_MEMO: Dict[Any, bool] = {}


def _field_type_is_excluded(field: Any) -> bool:
    """TYPE-based serialization floor (#1987) — the single authority both the
    eager (:meth:`DjangoJSONEncoder._serialize_model_safely`) and sidecar
    (:class:`_SidecarModelProxy`) paths call, so they can't drift (#1646).

    A field is excluded when its TYPE should never reach the client regardless
    of the field's NAME:

    - ``BinaryField`` — raw bytes, never sensibly rendered to a template;
      always dropped.
    - Any class in ``DJUST_CONFIG['sensitive_field_types']`` (matched by
      class name anywhere in the field's MRO).
    - Best-effort encrypted-field detection: any MRO class whose name
      case-INsensitively contains ``encrypted`` or ``fernet`` (django-encrypted-fields
      / django-fernet-fields and similar) — no hard dependency; excluded
      fail-closed. Because this heuristic can drop a field a project did NOT
      intend as sensitive, a one-shot DEBUG breadcrumb is logged per field
      class the FIRST time the heuristic (not the unconditional ``BinaryField``
      rule, not explicit config) drops it, so a false-positive "field silently
      vanished from the client" is diagnosable (#1987 review M1).

    ``FileField``/``ImageField`` are explicitly NOT excluded — they serialize a
    URL, the intended client payload.
    """
    configured = _sensitive_field_types()
    memo_key = (type(field), configured)
    hit = _FIELD_TYPE_EXCLUSION_MEMO.get(memo_key)
    if hit is not None:
        return hit

    # FileField (and its ImageField subclass) serialize a URL — never dropped.
    if isinstance(field, models.FileField):
        result = False
    elif isinstance(field, models.BinaryField):
        result = True
    else:
        mro_names = [k.__name__ for k in type(field).__mro__]
        if configured and any(n in configured for n in mro_names):
            result = True
        # Case-insensitive so a lowercased/oddly-cased variant can't slip the
        # floor (#1987 review M2). Configured names above stay case-EXACT (the
        # developer spells the class name they mean).
        elif any(("encrypted" in n.casefold() or "fernet" in n.casefold()) for n in mro_names):
            # The memo preserves the one-shot breadcrumb semantics: the warn
            # fires on the first (computed) drop per class and never again on
            # memo hits — same observable behavior as the un-memoized one-shot.
            _warn_heuristic_type_drop(type(field))
            result = True
        else:
            result = False

    _FIELD_TYPE_EXCLUSION_MEMO[memo_key] = result
    return result


def _model_class_of(obj: Any) -> type:
    """The model class whose per-model settings govern *obj*: ``type(obj)`` for a model instance, else
    the model class *obj* reports through ``__class__`` (a lazy wrapper does).

    ONE function for every reader of a per-model setting (``djust_exclude_fields``,
    ``djust_serializable_fields``, ``djust_serialize_sensitive_fields``, ``to_dict``, the column types of
    ``_meta``), so the eager serializer, the sidecar proxy, the JIT gate and the form floor cannot
    disagree (#1646). Asking ``__class__`` evaluates a lazy wrapper once and follows a wrapper of a
    wrapper; a wrapper that cannot be evaluated raises, and no setting is guessed. The common case costs
    one ``issubclass``. A floor handle reports an opaque ``__class__`` and is never taken for a model.
    """
    cls = type(obj)
    if issubclass(cls, models.Model):
        return cls
    claimed = getattr(obj, "__class__", None)
    if isinstance(claimed, type) and issubclass(claimed, models.Model):
        return claimed
    return cls


def _field_type_excluded_for(model_class: Any, field_name: str) -> bool:
    """Sidecar-path helper for the #1987 TYPE floor: resolve *field_name* on
    *model_class* and apply :func:`_field_type_is_excluded`. Non-fields
    (properties, methods, reverse relations that raise) are not type-excluded
    here — the name/method floor governs those."""
    try:
        field = model_class._meta.get_field(field_name)
    except Exception:
        return False
    return _field_type_is_excluded(field)


# Identity keys that are ALWAYS allowed even under a per-model allowlist —
# the client relies on these for {% if %} comparisons and __str__ display.
_IDENTITY_KEYS = frozenset({"pk", "id", "__str__", "__model__"})


class ModelName(str):
    """The ``__model__`` value :func:`model_identity` stamps: the model class name (#3947).

    A ``str`` subclass, so it reads, compares, hashes and ``json.dumps`` exactly as the plain
    name (the client wire is unchanged), and survives a dict copy or comprehension (the value
    object is reused). Its TYPE is the marker: the Rust engine reads it as ``Value::ModelName``
    and only that makes a map a model there (``Value::model_str``); a dict from user data with a
    plain-text ``__model__`` beside ``__str__`` and ``pk`` stays a dict. Nothing else constructs
    it.

    ``label`` names the CONCRETE model (``shop.Order``), which is what ``Model.__eq__`` compares:
    the engine's ``==`` between a serialized row and a model reads it (#4502).
    """

    __slots__ = ("label",)

    label: str

    def __new__(cls, name: str, label: str = "") -> "ModelName":
        self = super().__new__(cls, name)
        self.label = label
        return self


@functools.lru_cache(maxsize=None)
def _model_name(model_class: type) -> ModelName:
    """The one :class:`ModelName` of ``model_class``."""
    concrete = getattr(getattr(model_class, "_meta", None), "concrete_model", None)
    label = getattr(getattr(concrete, "_meta", None), "label", None)
    return ModelName(model_class.__name__, label if isinstance(label, str) else "")


class CalledName(str):
    """A row KEY whose value is a CALLED method's result (#4267).

    ``{% for u in users|dictsort:'get_username' %}{{ u.get_username }}``: the row holds the
    called value because the template prints it, while Django's ``dictsort`` never calls a
    method key, compares bound methods and renders ``""``. The JIT files such a key as a
    ``CalledName`` (``mixins.jit.mark_called_sort_keys``), only for a template that sorts by
    a method it also prints, so no other row pays for it. A ``str`` subclass: it hashes,
    compares and ``json.dumps`` exactly as the plain name, so the row reads the same
    everywhere. Its TYPE is the marker: the Rust engine reads it as ``ObjectKey::Method``,
    which only its ``dictsort`` treats differently. Nothing else constructs it.
    """

    __slots__ = ()


def value_text(value: Any) -> str:
    """The text Django prints for a non-model value read whole (#4269 review).

    What ``render_value_in_context`` does with the active settings: a datetime in
    the current time zone, then localized (a date, a datetime, a ``Decimal``, a
    float), then ``str``. The text a row carries under ``__str__`` beside the
    fields read off the same value (``{{ u.date_joined }}{{ u.date_joined.year }}``),
    for the codegen serializer and its Rust twin alike.
    """
    from django.utils.formats import localize
    from django.utils.timezone import template_localtime

    return str(localize(template_localtime(value)))


def model_identity(obj: Any) -> Dict[str, Any]:
    """The identity map standing in for a Django model — the ONLY producer.

    Six sites used to build this by hand, and they had drifted (#2322): only
    two stamped ``"__model__"``, and the two that did disagreed about key
    ORDER (``id, pk`` here, ``pk, id`` in ``jit.py``), which survives to the
    wire. Which producer fires depends on prefetch depth, on whether the
    template referenced a field, and on whether serialization raised — none of
    it visible from the consuming side, so a consumer keying on
    ``"__model__"`` was right in development and wrong in production the
    moment a relation crossed ``max_depth``.

    The cure is one producer rather than six correct copies (#1646): with a
    single place to answer "what does a model's identity map contain?", the
    marker is universal by construction and the next key added to
    :data:`_IDENTITY_KEYS` cannot land at five sites out of six.

    ``id`` and ``pk`` stay NATIVE types (``int``/``UUID``): the client compares
    them in ``{% if item.id == selected_id %}``, and stringifying either would
    break every such comparison silently.

    The key ORDER is part of the contract, not incidental — a dict's order
    survives ``json.dumps`` and msgpack, so two producers ordering differently
    is a wire-shape difference. It is the order the main path
    (``_serialize_model_safely``) has always emitted.
    """
    return {
        "id": obj.pk,
        "pk": obj.pk,
        "__str__": str(obj),
        "__model__": _model_name(obj.__class__),
    }


def is_serialized_model_map(value: Any) -> bool:
    """Whether ``value`` is the map :func:`model_identity` produced for a model.

    The READER of the shape :func:`model_identity` writes, kept beside it so the two cannot drift:
    a dict with a text ``__str__``, a :class:`ModelName` ``__model__`` and a ``pk`` key. This is
    the same shape the Rust engine reads (``Value::model_str``). The marker is the TYPE of the
    ``__model__`` value, which only :func:`model_identity` constructs, so a dict from user data
    carrying a plain-text ``__model__`` beside ``__str__`` and ``pk`` is an ordinary dict (#3947).
    """
    return (
        isinstance(value, dict)
        and isinstance(value.get("__str__"), str)
        and type(value.get("__model__")) is ModelName
        and "pk" in value
    )


#: Memoized result of :func:`_resolve_sensitive_fields` (#2685 perf). ``None``
#: means "not resolved yet"; the empty-denylist case is impossible because the
#: floor is never empty, so ``None`` is an unambiguous miss.
_SENSITIVE_FIELDS_CACHE: Optional[FrozenSet[str]] = None


def _invalidate_sensitive_fields_cache(**_kwargs: Any) -> None:
    """Drop the memoized denylist — receiver for Django's ``setting_changed``."""
    global _SENSITIVE_FIELDS_CACHE
    _SENSITIVE_FIELDS_CACHE = None


def _connect_sensitive_fields_invalidation() -> bool:
    """Wire cache invalidation to ``setting_changed``; report whether it took.

    The cache is enabled ONLY if this returns True. Without the signal a
    ``override_settings(DJUST_SENSITIVE_FIELDS=...)`` would be silently ignored
    by a stale cache — a fail-OPEN (too-narrow denylist), which is exactly the
    direction this module must never take. Failing to connect therefore
    disables memoization rather than accepting staleness.
    """
    try:
        from django.core.signals import setting_changed

        setting_changed.connect(_invalidate_sensitive_fields_cache)
        return True
    except Exception:  # pragma: no cover - Django too old / partially importable
        logger.debug("setting_changed unavailable; sensitive-field cache disabled")
        return False


#: Whether :func:`_resolve_sensitive_fields` may memoize (see above).
_SENSITIVE_FIELDS_CACHE_ENABLED = _connect_sensitive_fields_invalidation()


def _resolve_sensitive_fields() -> FrozenSet[str]:
    """Return the set of field names to always drop during model serialization.

    Unions the built-in ``_ALWAYS_EXCLUDED_FIELDS`` floor with the optional
    ``settings.DJUST_SENSITIVE_FIELDS`` (any iterable of field names). Resolved
    defensively: a missing setting, an unconfigured Django, or a non-iterable
    value all degrade gracefully to just the built-in floor — serialization
    must never raise because of this lookup.

    Memoized (#2685): this runs once per serialized OBJECT on the codegen /
    Rust-queryset gate, and each call reaches through Django's ``LazySettings``
    ``__getattr__``. Two conditions must BOTH hold before a result is cached,
    because every staleness mode here fails OPEN (a denylist narrower than the
    project configured):

    1. ``setting_changed`` connected, so ``override_settings`` invalidates.
    2. ``settings.configured`` was already True when the value was resolved —
       configuring settings for the first time does NOT fire ``setting_changed``,
       so a value read before ``settings.configure()``/``DJANGO_SETTINGS_MODULE``
       resolution must never be cached.
    """
    global _SENSITIVE_FIELDS_CACHE

    cached = _SENSITIVE_FIELDS_CACHE
    if cached is not None:
        return cached

    resolved = _resolve_sensitive_fields_uncached()

    if _SENSITIVE_FIELDS_CACHE_ENABLED:
        try:
            from django.conf import settings

            if settings.configured:
                _SENSITIVE_FIELDS_CACHE = resolved
        except Exception:  # pragma: no cover - defensive, matches the resolver
            pass

    return resolved


def _resolve_sensitive_fields_uncached() -> FrozenSet[str]:
    """The un-memoized body of :func:`_resolve_sensitive_fields`."""
    try:
        from django.conf import settings

        configured = getattr(settings, "DJUST_SENSITIVE_FIELDS", None)
    except Exception:
        configured = None

    if not configured:
        return _ALWAYS_EXCLUDED_FIELDS

    try:
        return _ALWAYS_EXCLUDED_FIELDS | frozenset(configured)
    except TypeError:
        logger.warning(
            "DJUST_SENSITIVE_FIELDS is not iterable (got %s); "
            "falling back to the built-in denylist only.",
            type(configured).__name__,
        )
        return _ALWAYS_EXCLUDED_FIELDS


def fast_json_loads(s: Union[str, bytes]) -> Any:
    """Parse a JSON string with the standard library's ``json``.

    This used ``orjson`` when it was installed. Every orjson release through
    3.13.0 carries unpatched advisories (PYSEC-2026-4403..4406, #4416), one of
    them in ``orjson.loads()`` itself: its object-key cache can hand back the
    wrong key on a hash collision, across requests. The patch JSON parsed here
    carries attribute names a template may take from data, so djust no longer
    calls orjson at all.
    """
    return json.loads(s)


#: Django's own encoder, instantiated once. ``default()`` is a pure function of
#: its argument, so one shared instance is safe.
_DJANGO_JSON_ENCODER = _DjangoJSONEncoder()


def django_json_datetime(value: Union[datetime, date, time, timedelta]) -> str:
    """The string Django's own ``DjangoJSONEncoder.default`` writes for *value*.

    **Called, not re-implemented** — the reason #2448's Rust side gives
    (``crates/djust_core/src/lib.rs::django_json_encoded`` calls the encoder
    too, and that is what kept its spelling exact). The rules are short enough
    to look transcribable and are not::

        datetime:  r = o.isoformat()
                   if o.microsecond:  r = r[:23] + r[26:]   # µs -> ms
                   if r.endswith("+00:00"):  r = r[:-6] + "Z"
        date:      o.isoformat()
        time:      raise if aware; r = o.isoformat()
                   if o.microsecond:  r = r[:12]            # a DIFFERENT slice
        timedelta: duration_iso_string(o)

    ``time``'s truncation is ``r[:12]``, not the ``datetime`` slice pair —
    #2462's own issue body quoted the datetime rule for both, which is the kind
    of transcription error calling the encoder cannot make.

    **The one refusal djust does not adopt.** ``default()`` raises
    ``ValueError: JSON can't represent timezone-aware times.`` for an aware
    ``datetime.time``. That is the more-permissive direction djust deliberately
    keeps for every unserialisable value (#2429, and the same choice
    ``django_json_encoded`` makes by failing closed), so an aware ``time`` takes
    its previous ``isoformat()`` spelling rather than 500-ing a render that
    used to work. It is the ONLY branch here that is not Django's answer, and it
    is a branch rather than a bare ``except`` so it cannot silently swallow a
    different failure.
    """
    if isinstance(value, time) and value.utcoffset() is not None:
        return value.isoformat()
    return cast(str, _DJANGO_JSON_ENCODER.default(value))


_ENCODER_DEPTH = threading.local()


def _encoder_depth() -> int:
    """The calling thread's ``DjangoJSONEncoder`` recursion depth."""
    return int(getattr(_ENCODER_DEPTH, "value", 0))


def _add_encoder_depth(delta: int) -> None:
    _ENCODER_DEPTH.value = _encoder_depth() + delta


class _EncoderDepthMeta(type):
    """Keeps ``DjangoJSONEncoder._depth`` per THREAD (#3074).

    The recursion-depth counter used to be a plain class attribute, shared by
    every thread. Two renders serialising models at the same time (a
    ``worker_threads`` pool, or an HTTP request thread beside the WebSocket
    thread) then read each other's depth: one session's nesting decided
    whether another's related objects were serialised, and an interleaved
    ``+=``/``-=`` could leave the counter off for the rest of the process.
    The class-level spelling ``DjangoJSONEncoder._depth`` still reads and
    writes the calling thread's value.
    """

    @property
    def _depth(cls) -> int:
        return _encoder_depth()

    @_depth.setter
    def _depth(cls, value: int) -> None:
        _ENCODER_DEPTH.value = value


class DjangoJSONEncoder(json.JSONEncoder, metaclass=_EncoderDepthMeta):
    """
    Custom JSON encoder that handles common Django and Python types.

    Automatically converts:
    - datetime/date/time → ISO format strings
    - UUID → string
    - Decimal → string (exact digits, matching Django's own encoder; #2239)
    - Component/LiveComponent → rendered HTML string
    - Django models → dict with id and __str__
    - QuerySets → list
    """

    # Recursion depth: a per-thread counter behind a class-level property
    # (``DjangoJSONEncoder._depth``), see ``_EncoderDepthMeta``. The instance
    # spelling (``self._depth``) reads and writes the same per-thread value.
    @property
    def _depth(self) -> int:
        return _encoder_depth()

    @_depth.setter
    def _depth(self, value: int) -> None:  # noqa: dead-method-allowed (subclass compat)
        _ENCODER_DEPTH.value = value

    # Cache @property names per model class to avoid repeated MRO walks
    _property_cache: Dict[type, List[str]] = {}

    @staticmethod
    def _get_max_depth() -> int:
        """Get max depth from config (lazy load to avoid circular import)"""
        from djust.config import config

        return int(config.get("serialization_max_depth", 3))

    def default(self, obj: Any) -> Any:
        # Track recursion depth to prevent infinite loops
        _add_encoder_depth(1)
        try:
            return self._default_impl(obj)
        finally:
            _add_encoder_depth(-1)

    def _default_impl(self, obj: Any) -> Any:
        # AsyncResult — emit dict so templates can read .loading/.ok/.failed/.result/.error.
        # Closes #1274. Must come before Component check (AsyncResult is a frozen
        # dataclass; doesn't subclass Component but Component check is duck-typed
        # against attrs that AsyncResult doesn't have, so order doesn't strictly
        # matter — kept early for clarity).
        from djust.async_result import AsyncResult

        if isinstance(obj, AsyncResult):
            return obj.to_dict()

        # Handle Component and LiveComponent instances (render to HTML)
        # Import from both old and new locations for compatibility
        from djust.components.base import Component, LiveComponent
        from djust.components.base import (
            Component as BaseComponent,
            LiveComponent as BaseLiveComponent,
        )

        if isinstance(obj, (Component, LiveComponent, BaseComponent, BaseLiveComponent)):
            return str(obj)  # Calls __str__() which calls render()

        # Handle set/frozenset → sorted list (#626)
        if isinstance(obj, (set, frozenset)):
            try:
                return sorted(obj)
            except TypeError:
                # Elements aren't comparable (mixed types) — return unsorted
                return list(obj)

        # datetime / date / time / timedelta -> Django's own spelling (#2462).
        #
        # This used to be a bare ``obj.isoformat()``, which is NOT what
        # ``DjangoJSONEncoder.default`` writes: it truncates microseconds to
        # milliseconds and rewrites a trailing ``+00:00`` to ``Z``. This encoder
        # feeds JSON that LEAVES the process -- the WebSocket frame
        # (``websocket.py``), the SSE stream (``sse.py``), the HTTP-API body
        # (``api/dispatch.py``) -- so the divergence was visible to every client
        # that parsed a timestamp out of a djust payload and compared it to one
        # Django wrote.
        #
        # ``timedelta`` joins the branch: Django's encoder has handled it since
        # forever (``duration_iso_string``) and this one raised ``TypeError``,
        # which is also why ``normalize_django_value`` documented it as an
        # "enhancement beyond DjangoJSONEncoder" -- a claim that was true of THIS
        # encoder and false of Django's.
        if isinstance(obj, (datetime, date, time, timedelta)):
            return django_json_datetime(obj)

        # Handle UUID
        if isinstance(obj, UUID):
            return str(obj)

        # Decimal -> str, exactly what Django's own ``DjangoJSONEncoder`` does
        # (#2239). This encoder feeds JSON that LEAVES the process — the
        # WebSocket frame (``websocket.py``), the SSE stream (``sse.py``), the
        # HTTP-API body (``api/dispatch.py``) — and a JSON *number* cannot
        # carry a Decimal's digits: ``Decimal('12345678901234567890.123456789')``
        # becomes ``1.2345678901234567e+19`` as a float. The Rust wire already
        # emits the digit string (``serialize_context``, #2214), so this is also
        # what makes the two wires agree.
        #
        # The one boundary that must NOT take the string is a round-trip whose
        # output is restored back ONTO the view — see
        # :class:`StateRoundtripJSONEncoder` and
        # :func:`decimal_for_state_roundtrip` below.
        if isinstance(obj, Decimal):
            return str(obj)

        # Handle Django FieldFile/ImageFieldFile (must check before Model)
        from django.db.models.fields.files import FieldFile

        if isinstance(obj, FieldFile):
            # Return URL if file exists, otherwise None
            if obj:
                try:
                    return obj.url
                except ValueError:
                    # No file associated with this field
                    return None
            return None

        # Handle Django model instances (must be before duck-typing check
        # since models with 'url' and 'name' properties would match file-like heuristic)
        if isinstance(obj, models.Model):
            return self._serialize_model_safely(obj)

        # Duck-typing fallback for file-like objects (e.g., custom file fields, mocks)
        # Must have 'url' and 'name' attributes (signature of file fields)
        if hasattr(obj, "url") and hasattr(obj, "name") and not isinstance(obj, type):
            # Exclude dicts, lists, and strings which might have these attrs
            if not isinstance(obj, (dict, list, tuple, str)):
                if obj:
                    try:
                        return obj.url
                    except (ValueError, AttributeError):
                        return None
                return None

        # Handle QuerySets
        if hasattr(obj, "model") and hasattr(obj, "__iter__"):
            # This is likely a QuerySet
            return list(obj)

        # Safety net: skip callable objects (e.g., dict.items method references
        # that leaked through JIT codegen). These should never be in serialized
        # context but can appear when template variable extraction picks up
        # dict method names like .items/.keys/.values.
        if callable(obj):
            logger.debug(
                "Skipping callable %s during JSON serialization",
                type(obj).__name__,
            )
            return None

        return super().default(obj)

    def _serialize_model_safely(self, obj: models.Model) -> Any:
        """Cache-aware model serialization that prevents N+1 queries.

        Only accesses related objects if they were prefetched via
        select_related() or prefetch_related(). Otherwise, only includes
        the FK ID without triggering a database query.

        Sensitive-field filtering (finding #19): fields named in the built-in
        denylist, ``settings.DJUST_SENSITIVE_FIELDS``, or a per-model
        ``djust_exclude_fields`` are dropped. A per-model
        ``djust_serializable_fields`` allowlist, when present, restricts output
        to exactly those fields (plus identity keys). A model-level
        ``to_dict()`` overrides everything (developer opt-out).
        """
        # Model-level to_dict() override — developer takes full ownership of the
        # client-bound payload (intentional opt-out from the denylist).
        to_dict = getattr(_model_class_of(obj), "to_dict", None)
        if callable(to_dict):
            try:
                return obj.to_dict()
            except Exception:
                logger.debug(
                    "Model %s.to_dict() raised; falling back to safe serialization",
                    type(obj).__name__,
                )

        # The identity keys first, then the model's fields on top. One producer
        # for that map (#2322) — see `model_identity`.
        result = model_identity(obj)

        # Resolve the effective denylist / allowlist / sensitive-opt-out once.
        denied = self._get_denied_fields(obj)
        allowed = self._get_allowlist_fields(obj)
        optout = self._get_sensitive_optout_fields(obj)

        for field in obj._meta.get_fields():
            if not hasattr(field, "name"):
                continue

            field_name = field.name

            # Sensitive-field filter (finding #19 / #1868 / #2614). Identity keys
            # always pass; the floor is unconditional unless deliberately opted
            # out; a sensitive-method NAME or ``_``-prefix is refused outright.
            if not self._attr_is_serializable(field_name, denied, allowed, optout):
                continue

            # TYPE-based floor (#1987): drop BinaryField / configured / encrypted
            # field types regardless of name — the SAME authority the sidecar
            # proxy uses, so the two paths can't drift (#1646).
            if _field_type_is_excluded(field):
                continue

            # Skip all reverse relations (ManyToOneRel, OneToOneRel, ManyToManyRel)
            # and many-to-many fields (forward or backward)
            # concrete=False means it's a reverse relation, not a forward FK/O2O
            if field.is_relation:
                is_concrete = getattr(field, "concrete", True)
                is_m2m = getattr(field, "many_to_many", False)
                if not is_concrete or is_m2m:
                    continue

            # Handle ForeignKey/OneToOne (forward relations only now)
            if field.is_relation and hasattr(field, "related_model"):
                if self._is_relation_prefetched(obj, field_name):
                    # Relation is cached, safe to access without N+1
                    try:
                        related = getattr(obj, field_name, None)
                    except Exception:
                        logger.debug(
                            "Failed to access relation '%s' on %s", field_name, type(obj).__name__
                        )
                        related = None

                    if related and _encoder_depth() < self._get_max_depth():
                        result[field_name] = self._serialize_model_safely(related)
                    elif related:
                        # Past the depth limit: the identity map and no fields.
                        # It carries `__model__` like every other producer since
                        # #2322 — before that, a consumer keying on the marker
                        # saw this related model as "not a model" purely because
                        # of how deep the prefetch happened to be.
                        result[field_name] = model_identity(related)
                    else:
                        result[field_name] = None
                else:
                    # Include FK ID without fetching the related object (no N+1!)
                    fk_id = getattr(obj, f"{field_name}_id", None)
                    if fk_id is not None:
                        result[f"{field_name}_id"] = fk_id
            else:
                # Regular field - safe to access
                try:
                    result[field_name] = getattr(obj, field_name, None)
                except (AttributeError, ValueError):
                    logger.debug(
                        "Skipping inaccessible field '%s' on %s", field_name, type(obj).__name__
                    )

        # Only include explicitly defined get_* methods (skip auto-generated ones)
        self._add_safe_model_methods(obj, result)

        # Include @property values defined on user model classes
        self._add_property_values(obj, result)

        return result

    @staticmethod
    def _get_denied_fields(obj: models.Model) -> FrozenSet[str]:
        """Effective set of field names to drop for *obj* (finding #19).

        Union of the global denylist (built-in floor + DJUST_SENSITIVE_FIELDS)
        and the per-model ``djust_exclude_fields`` iterable, if defined.
        """
        denied = _resolve_sensitive_fields()
        per_model = getattr(_model_class_of(obj), "djust_exclude_fields", None)
        if per_model:
            try:
                denied = denied | frozenset(per_model)
            except TypeError:
                logger.warning(
                    "%s.djust_exclude_fields is not iterable; ignoring it.",
                    _model_class_of(obj).__name__,
                )
        return denied

    @staticmethod
    def _get_allowlist_fields(obj: models.Model) -> Optional[FrozenSet[str]]:
        """Per-model ``djust_serializable_fields`` allowlist, or None.

        When present, ONLY these field names (plus identity keys) are
        serialized. Returns ``None`` when no allowlist is defined (the common
        case — denylist semantics apply instead).
        """
        allowlist = getattr(_model_class_of(obj), "djust_serializable_fields", None)
        if not allowlist:
            return None
        try:
            return frozenset(allowlist)
        except TypeError:
            logger.warning(
                "%s.djust_serializable_fields is not iterable; ignoring it.",
                _model_class_of(obj).__name__,
            )
            return None

    @staticmethod
    def _get_sensitive_optout_fields(obj: models.Model) -> FrozenSet[str]:
        """Per-model ``djust_serialize_sensitive_fields`` opt-out set (#1868).

        The ONLY mechanism that re-enables a hardcore-floor field
        (``password``/``is_superuser``/``is_staff`` and any
        ``DJUST_SENSITIVE_FIELDS`` / ``djust_exclude_fields`` addition). It is a
        deliberate, loudly-named declaration the developer must opt into — the
        per-model ``djust_serializable_fields`` allowlist alone can NOT re-expose
        a floor field. Returns an empty ``frozenset`` when unset (default deny).
        """
        optout = getattr(_model_class_of(obj), "djust_serialize_sensitive_fields", None)
        if not optout:
            return frozenset()
        try:
            return frozenset(optout)
        except TypeError:
            logger.warning(
                "%s.djust_serialize_sensitive_fields is not iterable; ignoring it.",
                _model_class_of(obj).__name__,
            )
            return frozenset()

    @staticmethod
    def _field_is_serializable(
        field_name: str,
        denied: FrozenSet[str],
        allowed: Optional[FrozenSet[str]],
        optout: FrozenSet[str] = frozenset(),
    ) -> bool:
        """Return True if *field_name* may be serialized (finding #19 / #1868).

        Precedence (the denylist floor is UNCONDITIONAL — #1868):
        1. Identity keys (pk/id/__str__/__model__) always pass.
        2. If *field_name* is in *denied* (the ``_ALWAYS_EXCLUDED_FIELDS`` floor
           unioned with ``DJUST_SENSITIVE_FIELDS`` / ``djust_exclude_fields``),
           it is dropped REGARDLESS of any allowlist — UNLESS the developer
           deliberately re-includes it via ``djust_serialize_sensitive_fields``
           (*optout*). A ``djust_serializable_fields`` allowlist alone can NOT
           re-expose a denied field; it may only NARROW the non-denied set.
        3. If a per-model allowlist (*allowed*) is set, only those fields pass
           (for the remaining, non-denied fields).
        4. Otherwise, the field passes.
        """
        if field_name in _IDENTITY_KEYS:
            return True
        # The floor wins first: a denied field is dropped even when an allowlist
        # names it. Only the explicit, deliberate opt-out lifts the floor.
        if field_name in denied and field_name not in optout:
            return False
        if allowed is not None:
            # Allowlist narrows the (now floor-cleared) set. A field opted back
            # in via *optout* but absent from the allowlist still passes —
            # opting a sensitive field in is itself an explicit "ship this".
            return field_name in allowed or field_name in optout
        return True

    @staticmethod
    def _attr_is_serializable(
        name: str,
        denied: FrozenSet[str],
        allowed: Optional[FrozenSet[str]],
        optout: FrozenSet[str] = frozenset(),
    ) -> bool:
        """The ONE per-attribute authority for a model reaching the client (#2614).

        Every channel that decides whether a model attribute ships — the eager
        field loop, the eager ``get_*`` method loop, the eager ``@property``
        loop and the template sidecar proxy (``_SidecarModelProxy``) — calls
        this and nothing else for the NAME decision, so the channels cannot
        drift (#1646); the JIT gate reaches it through :meth:`_attr_is_readable`,
        which adds the column-TYPE floor. Before
        #2614 the property loop consulted only ``_field_is_serializable`` while
        the sidecar also refused ``_SENSITIVE_MODEL_METHODS``; a ``@property``
        that *shadowed* ``get_session_auth_hash`` was serialized eagerly and
        refused lazily — and the permissive channel won, because the engine
        reads the eager dict before it falls back to the sidecar.

        Precedence, fail-closed (each step can only deny):
        1. ``_``-prefixed names are refused (Django parity — template
           resolution never touches them; also keeps ``_meta``/``_state`` off
           the wire). No opt-out lifts this.
        2. A sensitive / expensive model-method NAME (``_SENSITIVE_MODEL_METHODS``
           and the ``get_next_by_``/``get_previous_by_`` prefixes) is refused
           whatever kind of attribute carries it — method, ``@property``, or a
           field. Neither a ``djust_serializable_fields`` allowlist nor the
           ``djust_serialize_sensitive_fields`` opt-out lifts this: the opt-out
           is documented for floor FIELDS only, and widening it to the method
           set would re-expose ``get_session_auth_hash`` behind a flag named for
           fields (#1868 — never widen exposure).
        3. Otherwise the field floor / allowlist / opt-out precedence of
           ``_field_is_serializable`` applies.
        """
        if name.startswith("_"):
            return False
        if name in _SENSITIVE_MODEL_METHODS or name.startswith(_SENSITIVE_MODEL_METHOD_PREFIXES):
            return False
        return DjangoJSONEncoder._field_is_serializable(name, denied, allowed, optout)

    @staticmethod
    def _model_class_behind(obj: Any) -> Optional[type]:
        """The Django model class governing *obj*, else ``None`` for an object that is not a model.

        :func:`_model_class_of` (the one reader of "which class's settings apply", which
        sees through a lazy wrapper) narrowed to a model: the JIT gate keys its memo on this
        class and asks it for column types, and a non-model has no columns. A wrapper that
        cannot be evaluated raises here, as it does in :func:`_model_class_of`.
        """
        cls = _model_class_of(obj)
        return cls if issubclass(cls, models.Model) else None

    @staticmethod
    def _configured_sensitive_types() -> FrozenSet[str]:
        """The configured field-class names the TYPE floor drops (an input to its verdict)."""
        return _sensitive_field_types()

    @staticmethod
    def _attr_is_readable(
        name: str,
        model_class: Optional[type],
        denied: FrozenSet[str],
        allowed: Optional[FrozenSet[str]],
        optout: FrozenSet[str] = frozenset(),
    ) -> bool:
        """May a template read *name* off an instance of *model_class*? (the JIT gate's verdict)

        The name rules (:meth:`_attr_is_serializable`) AND the column-TYPE floor
        (:func:`_field_type_excluded_for`, #1987): the two checks the eager field loop
        makes one after the other and the sidecar proxy makes in the same order. Until
        this existed the JIT attribute gate made only the first, so a column the type
        floor drops (a ``BinaryField``, a configured or encrypted-named type) was read by
        a template that named it. The type floor is unconditional: an allowlist or an
        opt-out names a COLUMN, and neither lifts a column's type.

        *model_class* is ``None`` for an object that is not a model, which has no
        columns to type. The type floor governs COLUMNS: a name that is not a column
        (a property, a method, an annotation, a reverse relation) or whose field
        cannot be resolved is not type-excluded, as in :func:`_field_type_excluded_for`
        on the eager path, so a value carried by one of those is outside this floor.
        """
        if not DjangoJSONEncoder._attr_is_serializable(name, denied, allowed, optout):
            return False
        return model_class is None or not _field_type_excluded_for(model_class, name)

    def _is_relation_prefetched(self, obj: models.Model, field_name: str) -> bool:
        """Check if a relation was loaded via select_related/prefetch_related.

        This prevents N+1 queries by only accessing relations that are
        already cached in memory.
        """
        # Check Django's fields_cache (populated by select_related)
        state = getattr(obj, "_state", None)
        if state:
            fields_cache = getattr(state, "fields_cache", {})
            if field_name in fields_cache:
                return True

        # Check prefetch cache (populated by prefetch_related)
        prefetch_cache = getattr(obj, "_prefetched_objects_cache", {})
        if field_name in prefetch_cache:
            return True

        return False

    def _add_safe_model_methods(self, obj: models.Model, result: Dict[str, Any]) -> None:
        """Add only explicitly defined model methods, skip auto-generated ones.

        Django auto-generates methods like get_next_by_created_at(),
        get_previous_by_updated_at() which execute expensive cursor queries.
        We only want explicitly defined methods like get_full_name().
        """
        model_class = obj.__class__

        # ONE authority (#2614): Django's auto-generated N+1 methods, the
        # known-sensitive names, ``_``-prefixes and the field floor/allowlist/
        # opt-out (e.g. a get_password() getter) are all refused by
        # ``_attr_is_serializable`` — the same call the sidecar proxy makes.
        denied = self._get_denied_fields(obj)
        allowed = self._get_allowlist_fields(obj)
        optout = self._get_sensitive_optout_fields(obj)

        for attr_name in attribute_names(obj):  # dir() races class writes (#3151)
            if attr_name in result:
                continue
            if not attr_name.startswith("get_"):
                continue
            if not self._attr_is_serializable(attr_name, denied, allowed, optout):
                continue

            # Only include methods explicitly defined on the model class
            if not self._is_method_explicit(model_class, attr_name):
                continue

            try:
                attr = getattr(obj, attr_name)
                if callable(attr):
                    # ADR-024 Decision 2 (shared auto-call guard semantics):
                    # never call alters_data methods; leave
                    # do_not_call_in_templates callables un-called.
                    if getattr(attr, "alters_data", False) or getattr(
                        attr, "do_not_call_in_templates", False
                    ):
                        continue
                    value = attr()
                    if isinstance(value, (str, int, float, bool, type(None))):
                        result[attr_name] = value
            except Exception:
                # Skip methods that fail - they may require arguments,
                # access missing related objects, or have other runtime errors.
                logger.debug(
                    "Skipping method '%s' on %s during serialization", attr_name, type(obj).__name__
                )

    def _is_method_explicit(self, model_class: type, method_name: str) -> bool:
        """Check if method is explicitly defined, not auto-generated by Django.

        Auto-generated methods like get_next_by_* are not in the class __dict__
        of any user-defined model class, only in Django's base Model class.
        """
        for cls in model_class.__mro__:
            if cls is models.Model:
                break
            if method_name in cls.__dict__:
                return True
        return False

    def _add_property_values(self, obj: models.Model, result: Dict[str, Any]) -> None:
        """Add @property values defined on user model classes (not Django base)."""
        model_class = obj.__class__

        if model_class not in DjangoJSONEncoder._property_cache:
            prop_names = []
            for cls in model_class.__mro__:
                if cls is models.Model:
                    break
                for attr_name, attr_value in namespace(cls).items():  # #3151
                    if isinstance(attr_value, property):
                        prop_names.append(attr_name)
            DjangoJSONEncoder._property_cache[model_class] = prop_names

        cache = getattr(obj, "_djust_prop_cache", None)
        if cache is None:
            cache = {}
            obj._djust_prop_cache = cache

        # ONE authority (#2614): a @property named ``password`` (floor), a
        # ``@property`` that SHADOWS a sensitive method name
        # (``get_session_auth_hash``), or a ``_``-prefixed one is refused by the
        # same ``_attr_is_serializable`` the sidecar proxy calls. Before #2614
        # this loop consulted only the field floor, so the shadowing property
        # shipped eagerly while the sidecar refused it (#1646 drift).
        denied = self._get_denied_fields(obj)
        allowed = self._get_allowlist_fields(obj)
        optout = self._get_sensitive_optout_fields(obj)

        for attr_name in DjangoJSONEncoder._property_cache[model_class]:
            if not self._attr_is_serializable(attr_name, denied, allowed, optout):
                continue
            if attr_name not in result:
                if attr_name in cache:
                    result[attr_name] = cache[attr_name]
                    continue
                try:
                    val = getattr(obj, attr_name)
                    if isinstance(val, (str, int, float, bool, type(None))):
                        cache[attr_name] = val
                        result[attr_name] = val
                except Exception:
                    logger.debug(
                        "Skipping property '%s' on %s during serialization",
                        attr_name,
                        type(obj).__name__,
                    )


# ---------------------------------------------------------------------------
# The state-round-trip boundary (#2239; closed lossless in #2252)
#
# Three destinations take a serialized djust value, and they do NOT want the
# same representation of a ``Decimal``:
#
# 1. **The template context.** ``normalize_django_value``'s output is written
#    straight into it (``mixins/context.py``, ``mixins/jit.py``,
#    ``template/rendering.py``), so the Rust renderer sees it. A ``Decimal``
#    is carried there exactly, as ``Value::Decimal`` (#2214) — measured to
#    render identically to Django for every idiom in
#    ``python/tests/test_decimal_precision_2214.py``.
# 2. **The client wire.** ``DjangoJSONEncoder`` and the Rust
#    ``serialize_context`` both emit the exact digit string. A JSON number
#    cannot carry the digits, so ``str`` is the only lossless answer, and it
#    is what Django's own encoder returns.
# 3. **A round trip back ONTO the view** — the Django session
#    (``mixins/request.py``, ``runtime.py``, ``mixins/sticky.py``,
#    ``mixins/components.py``), restored by ``runtime.py`` and the declared
#    ``persist=`` restore paths. This one is neither of
#    the above: whatever is stored is ``safe_setattr``-ed back onto the view on
#    restore and lands in the template context on the very next render.
#
# Destination 3 can take NEITHER of the other two answers, which is what made
# it the residue of #2239:
#
# * **Not the raw ``Decimal``.** Django's session serializer is
#   ``json.dumps(obj, separators=(",", ":"))`` with NO encoder — see
#   ``django/core/signing.py``'s ``JSONSerializer``, which raises
#   ``TypeError``.
# * **Not the exact string.** A string restored into view state is a string in
#   the template, where ``{{ p|floatformat }}`` stops rounding and
#   ``{% if p > 10 %}`` compares lexically — the #2214 regression, one hop
#   later.
#
# #2239 therefore shipped ``float`` as "today's behaviour exactly, today's loss
# exactly". What #2252 changed is that the cost of that was measured, and it is
# NOT the "past ~15 significant digits" the issue framed it as. ``float`` is
# wrong for ordinary money too, in two ways needing no precision loss at all:
#
# * **The type changes.** ``Decimal('19.99')`` comes back a ``float``, so an
#   ordinary handler line — ``self.price + Decimal('1')`` — raises
#   ``TypeError: unsupported operand type(s)`` after a reconnect and not
#   before one.
# * **Trailing zeros are gone.** ``Decimal('19.90')`` comes back ``19.9`` and
#   renders ``19.9`` where Django renders ``19.90``. Measured across
#   {19.90, 0.00, 100.00, 2.50, 19.99} x {``{{ p }}``, ``|floatformat``,
#   ``|floatformat:2``, ``|stringformat:'s'``}: **10 of 20** cases disagree
#   with Django through the float round trip, against 2 of 20 through the
#   tagged one — and those 2 are the separate ``floatformat`` gap (#2253),
#   not this boundary.
#
# So destination 3 gets a TAGGED round trip: the shape
# ``encode_private_model_refs`` uses for models (#1994), under the same tag
# name the Rust binary encoding already uses for the same job (``DECIMAL_TAG``
# in ``crates/djust_core/src/lib.rs``, #2214).
#
# ``Decimal('19.99')`` is written as ``{"__djust_decimal__": "19.99"}``, which
# every JSON serializer on these paths accepts, and
# :func:`decode_state_roundtrip` turns back into a real ``Decimal`` at every
# restore site. Backward compatible in the useful direction: an untagged
# ``float`` from a session written by an older release passes straight through.
#
# COLLISION HAZARD, deliberately the same one the Rust side documents: a user
# dict that is exactly ``{"__djust_decimal__": <digit string>}`` and nothing
# else is misread as a ``Decimal`` on restore. The guard is the same three
# rules ``visit_map`` applies — exactly one key, that key, a ``str`` payload —
# plus a fourth the Rust side does not need, because Python's ``Decimal()``
# raises where Rust just stores the string: a payload ``Decimal`` refuses is
# left as a dict rather than raised on. The name is chosen to make the
# collision a thing you have to try to do.
#
# ONE function decides each direction, so the encoder adapter and the
# normalizer adapter can never drift apart (#1646), and every restore site
# decodes by the same rules.
# ---------------------------------------------------------------------------

#: The tag key. Must equal ``DECIMAL_TAG`` in ``crates/djust_core/src/lib.rs``
#: — the Rust ``visit_map`` decodes this exact shape, so the two halves of the
#: framework agree on what a tagged ``Decimal`` looks like. Pinned by
#: ``test_the_python_tag_is_the_rust_tag``.
STATE_DECIMAL_TAG = "__djust_decimal__"


def decimal_for_state_roundtrip(value: Decimal) -> Dict[str, str]:
    """Represent *value* for a boundary that restores its output onto the view.

    Returns the tagged form ``{"__djust_decimal__": "<exact digits>"}``, which
    every JSON serializer on those paths accepts and which
    :func:`decode_state_roundtrip` restores to a real ``Decimal`` — type and
    digits both. See the block comment above for why neither the raw
    ``Decimal`` (the serializers refuse it) nor the bare string (it stops being
    a number in the template) can be used here.

    Client-bound boundaries take the bare string instead
    (:class:`DjangoJSONEncoder`), and template-bound ones keep the ``Decimal``
    (:func:`normalize_django_value`).
    """
    return {STATE_DECIMAL_TAG: str(value)}


#: Tag a plain :class:`~djust.components.base.Component` is written under on
#: the state round trip (ADR-033 D6): ``{"__djust_component__": "<module>.
#: <qualname>", "state": {...}}`` — the same shape a descriptor's ``State``
#: dict already takes, so ``self.rating.value = 5`` survives a reconnect
#: exactly as ``self.nav.active = x`` does. Before this a component crossed
#: as its rendered HTML string and came back as a ``str``.
STATE_COMPONENT_TAG = "__djust_component__"

#: State keys a rehydrated component never takes from a payload: they are the
#: class's rendering configuration, not instance state.
_COMPONENT_RESERVED_KEYS = frozenset({"state", "template", "template_name", "component_id"})


def component_for_state_roundtrip(component: Any, *, normalize: bool = True) -> Dict[str, Any]:
    """The tagged, JSON-ready form of a plain component's state (ADR-033 D6).

    The state itself is normalised with ``state_roundtrip=True`` so a
    ``Decimal`` or a nested component inside it takes its own tagged form.
    An explicit ``id=`` is carried so the rendered element keeps it.
    """
    from djust._internal.state.normalizer import normalize_django_value

    cls = type(component)
    state = {k: v for k, v in dict(component.state).items() if not k.startswith("_")}
    if not normalize and any(callable(v) for v in state.values()):
        # The snapshot skips a view attribute that is callable; a component
        # whose state holds one is skipped the same way (the encoder turns
        # this into "attribute not persisted").
        raise TypeError(f"{cls.__name__} state holds a callable; not persistable")
    tagged: Dict[str, Any] = {
        STATE_COMPONENT_TAG: f"{cls.__module__}.{cls.__qualname__}",
        # Normalised for the session (the lossy path a view's own state takes
        # there); ``StateRoundtripJSONEncoder`` asks for the raw dict instead
        # so a value that cannot be serialised makes the attribute SKIP, as a
        # view's own does, rather than come back as ``str()`` garbage.
        "state": normalize_django_value(state, state_roundtrip=True) if normalize else state,
    }
    explicit_id = getattr(component, "_explicit_id", None)
    if explicit_id:
        tagged["id"] = explicit_id
    return tagged


def _rehydrate_component(tagged: Dict[str, Any]) -> Any:
    """A component instance for a :data:`STATE_COMPONENT_TAG` map, or the map
    itself when it cannot be honoured.

    The class is looked up in modules this process has ALREADY imported —
    never imported from the payload — and must subclass ``Component``; the
    instance is rebuilt through its own constructor with the saved state as
    kwargs, so a subclass ``__init__`` computes what it computes. Anything
    else (a module not yet imported, a class that is not a component, a
    constructor that refuses the kwargs) leaves the map untouched and logs
    once, the fail-soft rule the Decimal tag follows: a restore must not
    crash a reconnect, and the signed-snapshot caller falls back to
    ``mount()`` when the attribute is not what it expects.
    """
    import sys

    path = tagged.get(STATE_COMPONENT_TAG)
    state = tagged.get("state")
    if not isinstance(path, str) or not isinstance(state, dict) or "." not in path:
        return dict(tagged)
    module_name, _, qualname = path.rpartition(".")
    module = sys.modules.get(module_name)
    cls: Any = module
    for part in qualname.split("."):
        cls = getattr(cls, part, None) if cls is not None else None
    from djust.components.base import Component

    decoded = {k: decode_state_roundtrip(v) for k, v in tagged.items()}
    if not (isinstance(cls, type) and issubclass(cls, Component) and cls is not Component):
        logger.warning(
            "state round trip: %r is not an imported Component subclass; leaving the tag as a dict",
            path,
        )
        return decoded
    # Only public, non-configuration keys reach the constructor: a payload
    # must not set ``_explicit_id``/``_rust_instance``, nor swap the class's
    # ``template`` for its own (review 🟡5).
    kwargs = {
        k: v
        for k, v in decoded["state"].items()
        if isinstance(k, str) and not k.startswith("_") and k not in _COMPONENT_RESERVED_KEYS
    }
    explicit_id = tagged.get("id")
    if isinstance(explicit_id, str):
        kwargs["id"] = explicit_id
    try:
        return cls(**kwargs)
    except Exception as exc:  # noqa: BLE001 — any constructor refusal is fail-soft
        logger.warning(
            "state round trip: %s(**state) refused the saved kwargs %s (%s); leaving the tag as a dict",
            path,
            sorted(kwargs),
            type(exc).__name__,
        )
        return decoded


def decode_state_roundtrip(obj: Any, *, enums: Optional[Any] = None, strict: bool = False) -> Any:
    """Inverse of :func:`decimal_for_state_roundtrip` (#2252) and of
    :func:`component_for_state_roundtrip` (ADR-033 D6).

    Recursively replaces every ``{"__djust_decimal__": "<digits>"}`` map with
    the ``Decimal`` it stands for. Call this on ANY state read back from the
    Django session or a recorded/signed snapshot BEFORE it is applied to a
    view: an undecoded tag is strictly *worse* than the ``float`` it replaced,
    because it reaches the template as a dict rather than as a wrong number.

    Untagged values pass through unchanged, which is what makes state written
    by an older release keep working.

    Also restores every ``{"__djust_value__": [kind, payload]}`` map written by
    :func:`encode_state_value` (#4107): tuples, sets, dates, times, UUIDs,
    bytes and the rest, through a fixed table of constructors. An enum member
    is restored only from the classes in ``enums``. With ``strict=True`` a tag
    that cannot be restored raises :class:`StateValueError` instead of being
    left as a dict (the automatic state drops such an envelope whole).

    Fails soft on a payload ``Decimal`` refuses — ``{"__djust_decimal__": "hi"}``
    stays a dict — because a user dict that collides with the tag must not
    crash a reconnect.
    """
    if isinstance(obj, dict):
        # The same three rules the Rust ``visit_map`` applies (#2214): exactly
        # one key, that key, a string payload. Anything else is a real dict.
        if len(obj) == 1:
            payload = obj.get(STATE_DECIMAL_TAG)
            if isinstance(payload, str):
                try:
                    return Decimal(payload)
                except (InvalidOperation, ValueError):
                    # A colliding user dict whose payload is not a number, or is a digit string
                    # past the interpreter's int-conversion limit (the pure-Python ``_pydecimal``
                    # raises ``ValueError``, not ``InvalidOperation``, for it).
                    # Leave it alone rather than raise — see the docstring.
                    return dict(obj)
            tagged = obj.get(STATE_VALUE_TAG)
            if tagged is not None:
                try:
                    return _decode_tagged_value(tagged, enums, 0)
                except StateValueError:
                    if strict:
                        raise
                    # A colliding user dict, or an enum no resolver was given
                    # for: left as it is, as an invalid Decimal tag is.
                    return dict(obj)
        if STATE_COMPONENT_TAG in obj and "state" in obj and len(obj) <= 3:
            return _rehydrate_component(obj)
        return {k: decode_state_roundtrip(v, enums=enums, strict=strict) for k, v in obj.items()}
    if isinstance(obj, list):
        return [decode_state_roundtrip(v, enums=enums, strict=strict) for v in obj]
    if isinstance(obj, tuple):
        return tuple(decode_state_roundtrip(v, enums=enums, strict=strict) for v in obj)
    return obj


# ---------------------------------------------------------------------------
# The other plain Python values on the state round trip (#4107)
# ---------------------------------------------------------------------------

#: One tag for every other value JSON has no type for:
#: ``{"__djust_value__": [kind, payload]}``. ``kind`` selects a constructor
#: from the FIXED table in :func:`_decode_tagged_value`; nothing is imported or
#: called by name, and nothing is unpickled. A ``Decimal`` keeps its own tag
#: above (the Rust side reads that one).
STATE_VALUE_TAG = "__djust_value__"

#: Longest ``bytes`` value the round trip carries (the whole state has its own
#: size limit as well).
STATE_VALUE_MAX_BYTES = 256 * 1024


class StateValueError(ValueError):
    """A value the state round trip cannot carry, or a tag it cannot restore.

    ``reason`` is a short phrase for the developer; it never holds the value.
    """

    def __init__(self, reason: str, kind: str = "value") -> None:
        super().__init__(reason)
        self.reason = reason
        self.kind = kind


_STR_ONLY = frozenset({str})


def _tag(kind: str, payload: Any) -> Dict[str, Any]:
    return {STATE_VALUE_TAG: [kind, payload]}


def encode_state_value(
    value: Any,
    *,
    max_nodes: int = 200000,
    max_depth: int = 32,
    enums: Optional[Any] = None,
    convert: Optional[Callable[[Any], Any]] = None,
) -> Any:
    """*value* as JSON that :func:`decode_state_roundtrip` restores exactly.

    Type and value both come back: ``tuple``, ``set``, ``frozenset``,
    ``Decimal``, ``date``, ``datetime`` (naive, fixed-offset, UTC and
    ``zoneinfo``), ``time``, ``timedelta``, ``UUID``, ``bytes``, enum members,
    integers of any size, non-finite floats, and dictionaries whose keys are
    not strings. Only exact builtin types are taken: a subclass (a
    ``SafeString``, a lazy string, a ``namedtuple``, an ``OrderedDict``) is
    refused, never converted, as is every other object (a model instance, a
    queryset, a file, a callable).

    ``enums`` maps an enum CLASS to nothing in particular; only its membership
    is read: a member is encoded only if its class is in it, so that whatever
    is written can be resolved again without importing anything.

    Raises :class:`StateValueError` (its ``reason`` names the type, never the
    value; ``kind`` is ``"structure"`` for a value over ``max_nodes`` /
    ``max_depth``).
    """
    import base64
    import datetime as _dt
    import enum
    import uuid
    from zoneinfo import ZoneInfo

    nodes = [max_nodes]

    def zone(tz: Any) -> Any:
        if tz is None:
            return None
        if tz is _dt.timezone.utc:
            return "UTC+0"
        if type(tz) is _dt.timezone:
            return ["offset", int(tz.utcoffset(None).total_seconds() * 1000000)]
        if isinstance(tz, ZoneInfo) and tz.key:
            return ["zone", tz.key]
        raise StateValueError(
            "a datetime with a %s time zone cannot be saved; use zoneinfo or a fixed offset"
            % type(tz).__name__
        )

    isfinite = math.isfinite

    def children(values: Any, depth: int) -> List[Any]:
        """The members of a list (or a dict's values), encoded in order.

        One call per container, not per member (#3997): a member that encodes
        as itself (``None``, a ``bool``, a ``str``, a safe ``int``, a finite
        ``float``: most cells of a list of rows) is counted and depth-checked
        here exactly as :func:`walk` would, and kept; any other member goes to
        ``walk``. Members are visited in order, so the first refusal is the one
        ``walk`` alone would raise.
        """
        out: List[Any] = []
        append = out.append
        for child in values:
            kind = type(child)
            if (
                child is None
                or kind is str
                or kind is bool
                or (kind is int and -(2**53) < child < 2**53)
                or (kind is float and isfinite(child))
            ):
                nodes[0] -= 1
                if nodes[0] < 0 or depth > max_depth:
                    raise StateValueError("it is too large or too deeply nested", "structure")
                append(child)
            elif kind is ModelName:
                # The #3947 marker saves as its plain text: the saved form is JSON,
                # and the next sync's ``model_identity`` stamps it again.
                nodes[0] -= 1
                if nodes[0] < 0 or depth > max_depth:
                    raise StateValueError("it is too large or too deeply nested", "structure")
                append(str.__str__(child))
            else:
                append(walk(child, depth))
        return out

    def walk(item: Any, depth: int) -> Any:
        nodes[0] -= 1
        if nodes[0] < 0 or depth > max_depth:
            raise StateValueError("it is too large or too deeply nested", "structure")
        kind = type(item)
        if item is None or kind is bool or kind is str:
            return item
        if kind is ModelName or kind is CalledName:
            return str.__str__(item)
        if kind is int:
            return item if -(2**53) < item < 2**53 else _tag("int", str(item))
        if kind is float:
            return item if math.isfinite(item) else _tag("float", repr(item))
        if kind is list:
            return children(item, depth + 1)
        if kind is dict:
            # Every key an exact ``str`` (``map(type, ...)`` runs in C; an
            # empty dict is plain too), and not a lone ``__djust_`` key.
            plain = (not item or set(map(type, item)) == _STR_ONLY) and not (
                len(item) == 1 and next(iter(item)).startswith("__djust_")
            )
            if plain:
                return dict(zip(item, children(item.values(), depth + 1)))
            return _tag(
                "dict",
                [[walk(key, depth + 1), walk(child, depth + 1)] for key, child in item.items()],
            )
        if kind is tuple:
            return _tag("tuple", [walk(child, depth + 1) for child in item])
        if kind is set or kind is frozenset:
            members = [walk(child, depth + 1) for child in item]
            # Sorted by encoding: a set has no order, and two processes must
            # write the same bytes for the same set.
            members.sort(key=lambda member: json.dumps(member, sort_keys=True))
            return _tag("set" if kind is set else "frozenset", members)
        if kind is Decimal:
            return decimal_for_state_roundtrip(item)
        if kind is _dt.datetime:
            naive = item.replace(tzinfo=None)
            return _tag("datetime", [naive.isoformat(), zone(item.tzinfo), item.fold])
        if kind is _dt.date:
            return _tag("date", item.isoformat())
        if kind is _dt.time:
            naive_time = item.replace(tzinfo=None)
            return _tag("time", [naive_time.isoformat(), zone(item.tzinfo), item.fold])
        if kind is _dt.timedelta:
            return _tag("timedelta", [item.days, item.seconds, item.microseconds])
        if kind is uuid.UUID:
            return _tag("uuid", str(item))
        if kind is bytes:
            if len(item) > STATE_VALUE_MAX_BYTES:
                raise StateValueError("a bytes value over %d bytes" % STATE_VALUE_MAX_BYTES)
            return _tag("bytes", base64.b64encode(item).decode("ascii"))
        if isinstance(item, enum.Enum):
            if enums is None or kind not in enums:
                raise StateValueError(
                    "an enum member is saved only when its class is defined in, or imported "
                    "into, the module of the view (or is an attribute of the view class)"
                )
            return _tag("enum", [kind.__module__, kind.__qualname__, item.name])
        if convert is not None:
            # The caller's own plain form of an object (a model as its field
            # dict, as 1.3 saved it); it raises StateValueError to refuse.
            return walk(convert(item), depth + 1)
        raise StateValueError("a %s cannot be saved" % kind.__name__, "type:" + kind.__name__)

    return walk(value, 0)


def _decode_tagged_value(tagged: Any, enums: Optional[Any], depth: int) -> Any:
    """The fixed table of constructors. Raises :class:`StateValueError`."""
    import base64
    import datetime as _dt
    import uuid
    from zoneinfo import ZoneInfo

    if depth > 64 or type(tagged) is not list or len(tagged) != 2 or type(tagged[0]) is not str:
        raise StateValueError("not a tagged value")
    kind, payload = tagged

    def inner(item: Any) -> Any:
        return decode_state_roundtrip(item, enums=enums, strict=True)

    def zone(spec: Any) -> Any:
        if spec is None:
            return None
        if spec == "UTC+0":
            return _dt.timezone.utc
        if type(spec) is list and len(spec) == 2 and spec[0] == "offset" and type(spec[1]) is int:
            return _dt.timezone(_dt.timedelta(microseconds=spec[1]))
        if type(spec) is list and len(spec) == 2 and spec[0] == "zone" and type(spec[1]) is str:
            return ZoneInfo(spec[1])
        raise StateValueError("not a time zone")

    try:
        if kind == "tuple" and type(payload) is list:
            return tuple(inner(item) for item in payload)
        if kind in ("set", "frozenset") and type(payload) is list:
            members = [inner(item) for item in payload]
            return set(members) if kind == "set" else frozenset(members)
        if kind == "dict" and type(payload) is list:
            return {inner(pair[0]): inner(pair[1]) for pair in payload if len(pair) == 2}
        if kind == "int" and type(payload) is str:
            return int(payload)
        if kind == "float" and payload in ("nan", "inf", "-inf"):
            return float(payload)
        if kind == "date" and type(payload) is str:
            return _dt.date.fromisoformat(payload)
        if kind == "datetime" and type(payload) is list and len(payload) == 3:
            moment = _dt.datetime.fromisoformat(payload[0])
            return moment.replace(tzinfo=zone(payload[1]), fold=1 if payload[2] else 0)
        if kind == "time" and type(payload) is list and len(payload) == 3:
            clock = _dt.time.fromisoformat(payload[0])
            return clock.replace(tzinfo=zone(payload[1]), fold=1 if payload[2] else 0)
        if kind == "timedelta" and type(payload) is list and len(payload) == 3:
            days, seconds, micro = payload
            if not all(type(part) is int for part in payload):
                raise StateValueError("not a timedelta")
            return _dt.timedelta(days=days, seconds=seconds, microseconds=micro)
        if kind == "uuid" and type(payload) is str:
            return uuid.UUID(payload)
        if kind == "bytes" and type(payload) is str:
            return base64.b64decode(payload.encode("ascii"), validate=True)
        if kind == "enum" and type(payload) is list and len(payload) == 3:
            # Looked up among classes the caller already holds; never imported.
            for candidate in enums or ():
                if [candidate.__module__, candidate.__qualname__] == payload[:2]:
                    return candidate[payload[2]]
            raise StateValueError("an enum class this view does not reference")
    except StateValueError:
        raise
    except Exception:  # noqa: BLE001 — a malformed payload; its text may hold a stored value
        raise StateValueError("a malformed %s" % kind) from None
    raise StateValueError("an unknown kind of value")


class StateRoundtripJSONEncoder(DjangoJSONEncoder):
    """:class:`DjangoJSONEncoder` for a JSON round trip back onto the view.

    Identical in every respect except ``Decimal``, which
    :func:`decimal_for_state_roundtrip` writes in the tagged form so
    :func:`decode_state_roundtrip` can restore the real ``Decimal`` on the way
    back. Use this — never the plain encoder — when the ``json.dumps`` output
    is read back and assigned to view state, and pair it with a decode at the
    restore site.
    """

    def _default_impl(self, obj: Any) -> Any:
        if isinstance(obj, Decimal):
            return decimal_for_state_roundtrip(obj)
        from djust.components.base import Component

        if isinstance(obj, Component):
            # ADR-033 D6: state, not HTML, so it comes back a component.
            return component_for_state_roundtrip(obj, normalize=False)
        return super()._default_impl(obj)
