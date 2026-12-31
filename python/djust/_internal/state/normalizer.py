"""Direct Python-to-Python Django value normalizer and model-ref round-trip (#4530)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.db import models
from django.utils.datastructures import MultiValueDict
from django.utils.functional import Promise

from djust._mapping import mapping_items

from djust._internal.state.json_encoder import (
    DjangoJSONEncoder,
    _add_encoder_depth,
    component_for_state_roundtrip,
    decimal_for_state_roundtrip,
    django_json_datetime,
    logger,
    model_identity,
)
from djust._internal.state.sidecar import (
    _encoder,
)
from djust._internal.state.form_sidecar import (
    _crosses_as_encoded,
    render_form_value,
)


def normalize_django_value(value: Any, _depth: int = 0, *, state_roundtrip: bool = False) -> Any:
    """Convert Django/Python types to values djust's serializers can carry.

    This is the **pre-pass** for :class:`DjangoJSONEncoder`, not a replacement
    for it: for every type both handle, encoding the output is identical to
    encoding the input —

    .. code-block:: python

        json.dumps(normalize_django_value(v), cls=DjangoJSONEncoder)
        == json.dumps(v, cls=DjangoJSONEncoder)

    — while avoiding the serialise-then-parse round trip through JSON text,
    which is a meaningful speedup in hot paths (context serialization, state
    sync). ``TestParityWithJSONRoundtrip`` pins exactly that composition.

    The output is NOT ``json.dumps``-able on its own, because ``Decimal`` and
    the ``datetime`` family are carried through unconverted (see those branches
    below, #2239 / #2467). Every caller either hands it to the Rust renderer / a
    djust encoder — both of which take all of them — or passes
    ``state_roundtrip=True``.

    **Enhancements beyond DjangoJSONEncoder**: the following type would raise
    ``TypeError`` under ``json.dumps(value, cls=DjangoJSONEncoder)`` but is
    handled here as a convenience:

    - Promise    -- str() (Django lazy translation strings)

    ``timedelta`` used to be listed here too. It was never an enhancement over
    *Django's* encoder, which has always spelled it with ``duration_iso_string``
    -- only over djust's own, which raised. #2462 gave djust's encoder the same
    branch, so the two agree and the identity above covers it.

    **Non-serializable values (issue #292)**: If a value cannot be serialized,
    this function logs a warning and falls back to str(value). Configure
    ``strict_serialization=True`` in DJUST_CONFIG to raise TypeError instead.
    Always emits warning logs before fallback, even when not in strict mode.

    Supported types:
    - None, bool, int, float, str  -- pass through
    - Decimal                      -- carried through EXACTLY (see the branch, #2239);
                                      float() under ``state_roundtrip=True``
    - UUID                         -- str()
    - datetime, date, time,
      timedelta                    -- carried through UNCONVERTED (#2467), so Rust
                                      builds ``Value::Encoded`` (#2448) and the
                                      LiveView path answers what the raw path
                                      answers. Under ``state_roundtrip=True`` it
                                      takes ``DjangoJSONEncoder.default``'s
                                      spelling, which is NOT ``.isoformat()``:
                                      microseconds truncate to milliseconds and a
                                      trailing ``+00:00`` becomes ``Z`` (#2462)
    - Promise (lazy strings)       -- str()
    - dict                         -- recurse values
    - list / tuple                 -- recurse elements (always returns list)
    - set / frozenset              -- carried through UNCONVERTED (#2477), so Rust
                                      builds ``Value::Encoded`` with the ITEMS
                                      enumerated and the LiveView path answers what
                                      the raw path answers. Sorted list under
                                      ``state_roundtrip=True``
    - Django Model                 -- serialized via DjangoJSONEncoder._serialize_model_safely, then recursed
    - QuerySet                     -- list of normalized models
    - FieldFile / file-like        -- .url or None
    - Component / LiveComponent    -- str() (renders HTML)
    - callable                     -- carried through UNCONVERTED under ADR-027
                                      (#2621), so the resolution sink applies
                                      Django's own call rules; None on the two
                                      channels that cannot hold a live object —
                                      ``state_roundtrip=True`` and a callable
                                      the conversion does not model as an
                                      ``Encoded``.
    - anything that crosses as a
      ``Value::Encoded`` (a dict
      view, a ``complex``, a
      zero-``__len__`` or
      ``__bool__``-False class)     -- carried through UNCONVERTED (#2477/#2489),
                                      decided by ``_rust.crosses_as_encoded`` so the
                                      gate has one statement rather than two
    - anything else                -- str() fallback

    Args:
        value: The value to normalize.
        _depth: Internal recursion depth counter (do not set manually).
        state_roundtrip: Set by the callers whose output is written to the
            Django session or a signed snapshot and later restored back ONTO
            the view. Converts ``Decimal`` via
            :func:`decimal_for_state_roundtrip` so the result is
            ``json.dumps``-able by Django's encoder-less session serializer AND
            still behaves like a number once restored. See the block comment on
            :func:`decimal_for_state_roundtrip` for why those boundaries take
            neither the ``Decimal`` nor the exact string.
    """
    # Fast path: JSON-native primitives need no conversion
    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        return value

    # A `QueryDict` / `MultiValueDict` becomes `dict(value.items())` — the
    # LAST value per key, which is `QueryDict.__getitem__`'s rule and what
    # Django renders for `{{ qd.a }}` on `?a=1&a=2` (#2556). Handing the raw
    # object over instead does NOT read that way: the Rust `Value` extractor
    # walks the underlying `dict` storage and sees the LISTS, so `{{ qd.a }}`
    # rendered `['1', '2']`, `{{ qd.page|add:1 }}` `''` and
    # `{% if qd.page == '3' %}` false (PR #2596 Stage 11). The multi-values
    # and `.urlencode()` that `{% querystring my_qd a=2 %}` needs ride the raw
    # sidecar (`_protect_sidecar_tree` / the `rust_bridge` sidecar), which
    # keeps the object's type; this is the Value side only. Request data holds
    # strings, never a model, so nothing below it needs normalizing.
    if isinstance(value, MultiValueDict):
        return dict(value.items())

    # A dict SUBCLASS with its own spelling — a `QueryDict`, an `OrderedDict`,
    # a `defaultdict`, a user class with `__str__` — crosses as ITSELF so the
    # renderer spells `{{ v }}` as `str(o)`, which is what Django renders
    # (#2899, the dict half of #2704). The renderer's carrier still answers
    # `{{ v.k }}` / `|length` / `{% if v %}` through the live object. ONE
    # authority on which objects that is: `_rust.crosses_as_encoded`, asked
    # the way the fallback below asks it. A subclass that inherits the dict
    # spelling (`TypedState`, `class D(dict)`) answers False and stays a map.
    # The session boundary (`state_roundtrip=True`) cannot take the object,
    # and a `MultiValueDict` keeps the last-value map ABOVE (#2556): the
    # object would not survive a state-backend round trip, and a raw one —
    # `{{ request.GET }}` through the sidecar, the bare entry points — still
    # reaches the renderer's own arm and spells itself.
    if not state_roundtrip and isinstance(value, dict) and _crosses_as_encoded(value):
        return value

    # Containers -- recurse
    if isinstance(value, dict):
        return {
            k: normalize_django_value(v, _depth, state_roundtrip=state_roundtrip)
            for k, v in mapping_items(value)
        }

    if isinstance(value, (list, tuple)):
        items = [
            normalize_django_value(item, _depth, state_roundtrip=state_roundtrip) for item in value
        ]
        kind = type(value)
        if kind is list or kind is tuple or state_roundtrip:
            return items
        # A namedtuple keeps its type, so its members keep their field names on
        # the render path (``{{ cols.0.key }}``, a ``{% data_table %}`` column):
        # the engine reads it as Django does, by field and by index (#4141). Its
        # members are normalized like a list's. The one rebuild the template
        # serializer also uses (#3849); the session boundary
        # (``state_roundtrip``) cannot take it and keeps the list.
        if isinstance(value, tuple):
            from djust.template.serialization import rebuild_namedtuple

            rebuilt = rebuild_namedtuple(value, items)
            if rebuilt is not None:
                return rebuilt
        return items

    # set / frozenset -> the value ITSELF (#2477), except at the state-roundtrip
    # boundary, where it takes the sorted list #626 gave it.
    #
    # The ``Decimal`` and ``datetime`` branches below, verbatim, and for the
    # same reason. A sorted list is not a set to the renderer: a list is
    # SUBSCRIPTABLE, so ``{{ tags|first }}`` rendered an element where Django
    # raises ``TypeError: 'set' object is not subscriptable``, ``{{ tags }}``
    # rendered ``['a']`` where Django writes ``{'a'}``, and ``|pprint`` and
    # ``|slice`` followed it. Rust carries a set exactly, as a
    # ``Value::Encoded`` holding ``str(o)``, ``bool(o)``, ``len(o)``,
    # ``repr(o)`` and its ITEMS (#2466/#2477/#2489), so the LiveView path now
    # answers what the raw ``render_template`` path answers.
    #
    # The list was not merely a spelling: it also DECIDED the four cells above.
    # Carrying the object moves the decision to the one place that can make it
    # from the object itself.
    #
    # ``state_roundtrip=True`` is the one boundary that cannot take the live
    # object -- Django's session serializer passes no encoder and ``json.dumps``
    # refuses a set -- and every ``request.session[...]`` write already sets it.
    if isinstance(value, (set, frozenset)):
        if not state_roundtrip:
            return value
        try:
            items = sorted(value)
        except TypeError:
            # Elements aren't comparable (mixed types) — return unsorted
            items = list(value)
        return [
            normalize_django_value(item, _depth, state_roundtrip=state_roundtrip) for item in items
        ]

    # Django lazy translation strings (Promise) -- must be before str check
    # since Promise is not a str subclass
    if isinstance(value, Promise):
        return str(value)

    # Decimal -> the Decimal itself (#2239).
    #
    # This function's output goes into the TEMPLATE CONTEXT
    # (``mixins/context.py``, ``mixins/jit.py``, ``template/rendering.py``,
    # ``mixins/rust_bridge.py``), so the Rust renderer sees it. Rust carries a
    # ``Decimal`` exactly, as ``Value::Decimal`` (#2214) — through
    # ``update_state``, through the msgpack state-backend round trip, and out
    # to the wire as the exact digit string. Verified against real Django in
    # ``python/tests/test_decimal_precision_2214.py``.
    #
    # Neither of the two conversions works here, which is why the fix is this
    # branch and not a different one:
    #
    # - ``float`` (what this used to do) loses every digit past ~15 significant
    #   ones: ``Decimal('12345678901234567890.123456789')`` becomes
    #   ``1.2345678901234567e+19``. ``DecimalField`` is Django's money type.
    # - ``str`` — the right answer at the wire, and what ``DjangoJSONEncoder``
    #   above now returns — is wrong HERE, because a string is a string to the
    #   renderer: ``{{ p|floatformat }}`` stops rounding and ``{% if p > 10 %}``
    #   compares lexically. Both measured.
    #
    # The exposure this closes is not a rare fallback. ``mixins/jit.py`` calls
    # this function at seven sites (197, 202, 210, 293, 302, 307, 347) and its
    # fallbacks are ordinary: JIT unavailable, template-variable extraction
    # returning None, no paths extracted for the variable, or the Rust
    # serializer not capturing every expected path — it cannot read
    # ``@property`` attributes, so a model with a ``@property`` in the template
    # sends the WHOLE object down this path.
    #
    # ``state_roundtrip=True`` is the one boundary that cannot take it: see
    # ``decimal_for_state_roundtrip``.
    if isinstance(value, Decimal):
        return decimal_for_state_roundtrip(value) if state_roundtrip else value

    # UUID -> str
    if isinstance(value, UUID):
        return str(value)

    # datetime / date / time / timedelta -> the value ITSELF (#2467), except at
    # the state-roundtrip boundary, where it takes the encoder's own spelling
    # (#2462).
    #
    # The ``Decimal`` branch above, verbatim, and for the same reason. This
    # function's output goes into the TEMPLATE CONTEXT, so the Rust renderer
    # sees it -- and Rust carries the whole datetime family exactly, as
    # ``Value::Encoded`` (#2448), which holds ``str(o)``, Django's encoder
    # spelling, CPython's ``tp_name`` and (since #2458) ``bool(o)``. Flattening
    # to a string here meant that variant was never constructed on the LiveView
    # path, so every downstream decision was made on TEXT and djust's two paths
    # answered differently for the same value:
    #
    # - ``{% if p %}`` over ``timedelta(0)`` was ``T`` here and ``F`` on the raw
    #   path, because a non-empty string is truthy;
    # - ``{{ p }}`` rendered the ISO string rather than ``str(o)``;
    # - and the sharpest one, which is a PERMISSIVENESS gap rather than a
    #   spelling: the seven #2451 filters that refuse a non-iterable were handed
    #   the string ``"P0DT00H00M00S"`` and iterated its thirteen CHARACTERS,
    #   so ``{{ p|unordered_list }}`` emitted thirteen ``<li>``s where Django
    #   raises ``TypeError: 'datetime.timedelta' object is not iterable``.
    #
    # The documented identity above survives this, exactly as it survives for
    # ``Decimal``: ``json.dumps`` with either encoder handles a datetime, so
    # every wire consumer emits byte-identical bytes with and without the
    # pre-pass. ``state_roundtrip=True`` is the one boundary that cannot take
    # the live object -- Django's session serializer passes no encoder -- and
    # every ``request.session[...]`` write already sets it.
    #
    # ``django_json_datetime`` is still the converter there, so the ordering
    # subtlety (``datetime`` before ``date``, since ``datetime`` IS a ``date``)
    # stays inside ``DjangoJSONEncoder.default``, which is where Django keeps it.
    if isinstance(value, (datetime, date, time, timedelta)):
        return django_json_datetime(value) if state_roundtrip else value

    # Django Form / BoundField — must come before FieldFile check because
    # Form/BoundField objects don't have `.url` but duck-typing could match.
    form_result = render_form_value(value)
    if form_result is not None:
        return form_result

    # Django FieldFile / ImageFieldFile (must check before Model)
    from django.db.models.fields.files import FieldFile

    if isinstance(value, FieldFile):
        if value:
            try:
                return value.url
            except ValueError:
                return None
        return None

    # Django Model -> serialize via encoder, then normalize nested values
    if isinstance(value, models.Model):
        max_depth = DjangoJSONEncoder._get_max_depth()
        if _depth >= max_depth:
            # At max depth, the identity map and no fields (#2322).
            return model_identity(value)
        # Increment DjangoJSONEncoder._depth so _serialize_model_safely
        # respects the depth limit for prefetched relations.
        _add_encoder_depth(1)
        try:
            model_dict = _encoder._serialize_model_safely(value)
        finally:
            _add_encoder_depth(-1)
        return normalize_django_value(model_dict, _depth + 1, state_roundtrip=state_roundtrip)

    # Duck-typing fallback for file-like objects (must be after Model check)
    if hasattr(value, "url") and hasattr(value, "name") and not isinstance(value, type):
        if not isinstance(value, (dict, list, tuple, str)):
            if value:
                try:
                    return value.url
                except (ValueError, AttributeError):
                    return None
            return None

    # QuerySet -> list of normalized models
    if hasattr(value, "model") and hasattr(value, "__iter__"):
        return [
            normalize_django_value(item, _depth, state_roundtrip=state_roundtrip) for item in value
        ]

    # AsyncResult -> serializable dict (closes #1274). Must come before Component
    # check since AsyncResult is its own frozen dataclass. Recurse via
    # normalize_django_value so the inner ``result`` payload (which may be a
    # Django Model, dict, list, etc.) is normalized too.
    from djust.async_result import AsyncResult

    if isinstance(value, AsyncResult):
        return normalize_django_value(value.to_dict(), _depth + 1, state_roundtrip=state_roundtrip)

    # Components -> rendered HTML string
    try:
        from djust.components.base import BoundComponent, Component, LiveComponent

        if isinstance(value, Component) and state_roundtrip:
            # ADR-033 D6: the session carries a plain component as its
            # tagged state, never as the HTML it rendered.
            return component_for_state_roundtrip(value)
        if isinstance(value, (Component, LiveComponent)):
            return str(value)
        # ADR-034 C3: a keyed collection renders as its ordered members. It is
        # never session state: its members persist as their own record.
        if getattr(type(value), "_djust_component_collection", False):
            if state_roundtrip:
                raise TypeError("An interactive collection is not session state")
            return {
                "values": [
                    normalize_django_value(member, _depth + 1, state_roundtrip=False)
                    for member in value.values
                ]
            }
        # ADR-031: a class-level component crosses as its rendered HTML when it
        # declares a template (``{{ nav }}`` — ``{{ nav.active }}`` still
        # resolves through the raw-object sidecar), otherwise as its State so
        # the eager map answers ``{{ nav.active }}``. The session round trip
        # (``state_roundtrip=True``) always carries the State.
        if isinstance(value, BoundComponent):
            if not state_roundtrip and (value.template or value.template_name):
                return str(value)
            return normalize_django_value(
                dict(value.state), _depth + 1, state_roundtrip=state_roundtrip
            )
    except ImportError:
        pass  # components module is optional; skip check if not installed

    # Safety net: skip callables (matches encoder behavior) -- EXCEPT under
    # ADR-027, where the resolution sink decides instead of this arm (#2621).
    #
    # This arm is why the LiveView path answered `None` for `{{ callable }}`,
    # `{{ var.callable }}` and `{{ k }}`-on-a-class (rows J / J2 / Q of the
    # characterization net) while the plain path -- which has no
    # `normalize_django_value` in front of it -- answered Django's bytes with
    # the flag ON. The value never reached Rust at all: `None` IS a `Value`,
    # so the value stack answered first and the sidecar's raw object was never
    # consulted. Rows P / P0 are the same cause with a sharper edge: with no
    # handle to walk, the pre-ADR sidecar walk's unguarded string-key
    # `get_item` reached `__class_getitem__` and rendered a `types.GenericAlias`
    # spelled with the STRING key (a segfault until the #2624 depth ceiling).
    #
    # Under the flag the callable crosses RAW and `walk_live`'s root
    # `maybe_call` decides, which is where Django's own rules already live:
    # `alters_data` -> `CallOutcome::Empty`, `do_not_call_in_templates` -> as
    # is, a raising body propagates (#2506 never fails open), and a component
    # mutator is a bound method reached by LOOKUP, so the
    # `TemplateMutatorGuard` re-stamp (#2507) governs it unchanged. Nothing
    # here invokes the callable; the arm only stops dropping it.
    #
    # Two boundaries keep the arm:
    #
    # * `state_roundtrip=True` -- the session / signed-snapshot channel is
    #   written by an encoder-less serializer and CANNOT hold a live object,
    #   the same reason the `Decimal` / `datetime` / `set` branches above split
    #   on it. A callable in public state still persists as `None`.
    # * `crosses_as_encoded` false -- a callable the conversion does NOT model
    #   as an `Encoded` (there is no handle to walk) keeps today's answer
    #   rather than taking the `str()` fallback below.
    if callable(value):
        if not state_roundtrip and _crosses_as_encoded(value):
            return value
        logger.debug(
            "Skipping callable %s during normalization",
            type(value).__name__,
        )
        return None

    # Final fallback - warn before str() conversion
    from djust.config import config

    value_type = type(value).__name__
    # `getattr` with a default, NOT a bare read (#2488). `__module__` is not
    # guaranteed: `type(name, bases, ns)` fills it from the CALLING FRAME's
    # `__name__`, so a class built in a namespace that has none — which is
    # exactly what `eval(compile(...), {})` gives you — has no `__module__` at
    # all and the attribute lookup RAISES. This is the render path (every
    # WebSocket event normalizes the context), and the value that reaches this
    # branch is already the "we cannot serialize this" case, so an unguarded
    # read turns a helpful warning into a 500 — a crash inside the error
    # handling, which is the branch least likely to be exercised.
    value_module = getattr(type(value), "__module__", "<unknown>")
    msg = (
        f"LiveView state contains non-serializable value: {value_type} "
        f"(from {value_module}). This will be converted to a string, "
        f"which may cause AttributeError on deserialization. "
        f"Consider using self._<attr> for private state, or re-initialize "
        f"in mount()/event handlers. See: https://djust.org/docs/guides/services.md"
    )

    # Always warn, even if not in strict mode
    logger.warning(msg)

    # In strict mode, raise instead of falling back
    if config.get("strict_serialization", False):
        raise TypeError(msg)

    # An object the CONVERSION models -- carried through, not stringified
    # (#2477/#2489).
    #
    # Placed AFTER the warning and the strict-mode raise, deliberately, and the
    # ordering is the whole of the DX decision here. #292's warning is about
    # LiveView STATE, and its text stays true of the boundary it names: the
    # state paths pass `state_roundtrip=True`, which never reaches this line,
    # and a value that survives to the RENDERER as a `Value::Encoded` still
    # comes back off a msgpack round trip as its display string. So the signal
    # a project gets about putting a service object in public state is
    # unchanged, in volume and in wording, and only the value the RENDERER sees
    # moves.
    #
    # What moves: `impl FromPyObject for Value` carries a `dict_keys`, a
    # `complex`, a zero-`__len__` class and a falsy `__iter__` class EXACTLY,
    # as a `Value::Encoded` holding `str(o)`, `bool(o)`, `len(o)`, `repr(o)`,
    # its attributes and its items. Stringifying here meant the LiveView path
    # handed the renderer `str(o)` while `render_template` handed it the
    # object, so `{% if p %}` was `T` here and `F` there for an empty
    # `dict_keys`, and `{{ p|length }}` counted the thirteen characters of
    # `"dict_keys([])"`.
    #
    # `_rust.crosses_as_encoded` RUNS the conversion and asks what came out,
    # rather than re-stating its gate: a Python copy would be a second
    # statement of one question and would drift on the first widening (#1646).
    # It answers FALSE for the `__dict__` bulk-dump arm and for every EARLIER
    # arm — a `bytes` and a `deque` are claimed by PyO3's sequence extraction
    # and cross as a `Value::List`, so they keep the `str()` below and
    # `{{ p }}` still renders `b'ab'` rather than `[97, 98]`.
    #
    # `state_roundtrip=True` is the one boundary that cannot take the live
    # object, for the reason the `Decimal` / `datetime` / `set` branches above
    # record: its output is written to the Django session by an encoder-less
    # serializer.
    if not state_roundtrip and _crosses_as_encoded(value):
        return value

    return str(value)


# ---------------------------------------------------------------------------
# Private-state model-reference round-trip (#1994)
#
# A Django model cached on a PRIVATE (``_``-prefixed) LiveView attr is persisted
# to the session so it survives the HTTP-POST-fallback / reconnect restore path
# (which does NOT re-run ``mount()``). The session is JSON-serialized, so a live
# model can't be stored as-is; the old path ran ``normalize_django_value`` over
# private state, which turned the model into the LOSSY *client* dict
# (``{"pk", "__str__", <fields>}``) — so on restore ``self._workspace`` came back
# a plain ``dict`` and ``self._workspace.memberships`` raised ``AttributeError``.
#
# Instead, encode each model as a re-hydratable REFERENCE and re-fetch it from
# the DB on restore, so a private model attr round-trips AS A MODEL. Private
# state is server-side view cache, not client-bound payload — the serialization
# floor does not apply here (nothing is sent to the client).
# ---------------------------------------------------------------------------

_PRIVATE_MODEL_REF_KEY = "__djust_model_ref__"


def encode_private_model_refs(obj: Any) -> Any:
    """Recursively replace Django ``Model`` instances with a re-hydratable ref
    ``{"__djust_model_ref__": "<app_label>.<model_name>", "pk": <pk>}`` (#1994).

    Recurses into ``dict`` values and ``list``/``tuple`` items so a model nested
    inside a private container is encoded too. Non-model values pass through
    unchanged (they are handled by the existing ``normalize_django_value`` /
    JSON session serialization).
    """
    if isinstance(obj, models.Model):
        return {
            _PRIVATE_MODEL_REF_KEY: f"{obj._meta.app_label}.{obj._meta.model_name}",
            "pk": obj.pk,
        }
    if isinstance(obj, dict):
        return {k: encode_private_model_refs(v) for k, v in mapping_items(obj)}
    if isinstance(obj, (list, tuple)):
        return [encode_private_model_refs(v) for v in obj]
    return obj


def decode_private_model_refs(obj: Any) -> Any:
    """Inverse of :func:`encode_private_model_refs` — re-hydrate model-ref dicts
    back to model instances via a fresh DB fetch by pk (#1994).

    A ref whose row no longer exists (deleted between save and restore) or whose
    model is gone re-hydrates to ``None`` with a warning rather than raising —
    a stale cached model must not hard-crash a reconnect, and handler code that
    reads it typically already guards (``self._x.attr if self._x else ...``).
    """
    if isinstance(obj, dict):
        if _PRIVATE_MODEL_REF_KEY in obj and "pk" in obj:
            return _rehydrate_private_model_ref(obj[_PRIVATE_MODEL_REF_KEY], obj["pk"])
        return {k: decode_private_model_refs(v) for k, v in mapping_items(obj)}
    if isinstance(obj, list):
        return [decode_private_model_refs(v) for v in obj]
    return obj


def _rehydrate_private_model_ref(label: Any, pk: Any) -> Any:
    from django.apps import apps

    try:
        model_cls = apps.get_model(label)
        return model_cls.objects.get(pk=pk)
    except Exception:
        logger.warning(
            "djust: could not re-hydrate private model %s(pk=%r) on state restore; setting to None",
            label,
            pk,
        )
        return None
