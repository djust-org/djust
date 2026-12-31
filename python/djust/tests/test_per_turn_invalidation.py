"""When each per-turn shortcut must NOT reuse what it has (#3996, #3997, #3999).

One section per thing a turn now reuses or skips. Each states the rule that
invalidates it and tests it with a change made AFTER the value was captured
(CLAUDE.md, "Mutation-after-capture test discipline"). Where a test's point is
"the stale value is not served", a sibling serves it on purpose (the freshness
check forced to pass) and asserts the stale answer then appears, so the test is
known to reach the case.

* the per-class exposure contract and provider manifest (``_ClassFacts``),
* the request-scoped fingerprints, and what #1786 still keeps out,
* ``_is_json_serializable`` answering by type,
* the event snapshot's skipped hops,
* the ids ``_collect_sub_ids`` no longer collects,
* and the post-event snapshot's walks the sync reuses (#3999), with a change
  made on each side of the snapshot.
"""

from __future__ import annotations

import ast
import enum
import json
import logging
import pathlib
import uuid
import weakref
from collections import OrderedDict, defaultdict, namedtuple
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Dict, List

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core import signing
from django.test import RequestFactory
from django.utils.functional import SimpleLazyObject, lazy
from django.utils.safestring import mark_safe

from djust import LiveView, event_handler
from djust._internal.exposure import core as _exposure
from djust._internal.state import per_turn as _per_turn
from djust._internal.exposure.core import (
    ExposureContract,
    ExposureError,
    FieldExposure,
    ProviderContract,
    provider_contracts_for,
    provider_owners,
)
from djust.components.descriptors.base import LiveComponent, TypedState
from djust.decorators import state
from djust.mixins import context as context_module
from djust.mixins import rust_bridge
from djust.tests import _per_turn_harness as harness
from djust.tests._frames import legacy_type

MODULE = __name__
PACKAGE = pathlib.Path(__file__).resolve().parents[1]
ws = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]


# =====================================================================================
# 1. The per-class contract
# =====================================================================================


def new_view_class(**body: Any) -> type:
    """A fresh explicit view class, so no test sees another's cache entry."""
    namespace = {"exposure_policy": "explicit", "template": "<div dj-root></div>", **body}
    namespace.setdefault("count", state(0, persist="server"))
    return type("Fresh", (LiveView,), {"__module__": MODULE, **namespace})


def declare(cls: type, name: str, descriptor: Any) -> None:
    """Assign a ``state()`` field to an existing class, as a class body would."""
    descriptor.__set_name__(cls, name)
    setattr(cls, name, descriptor)


def summary(cls: type) -> Any:
    """Everything a contract says, as comparable data."""
    contract = ExposureContract.from_view_class(cls)
    return (
        contract.schema,
        contract.version,
        {name: (policy.persist, policy.client) for name, policy in contract.fields.items()},
        tuple(provider.name for provider in contract.providers),
        tuple(sorted(provider_owners(cls))),
    )


def uncached(cls: type) -> Any:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_per_turn, "disabled", frozenset({"contract_cache"}))
        return summary(cls)


class _Mixin:
    """A base the mutations below reach through."""


def _add_field(cls: type) -> None:
    declare(cls, "added", state("", persist="client", client=True))


def _remove_field(cls: type) -> None:
    del cls.count


def _replace_with_property(cls: type) -> None:
    cls.count = property(lambda self: "not state")


def _regrant(cls: type) -> None:
    declare(cls, "count", state(0, persist="client", client=True))


def _rebind_exposure_in_place(cls: type) -> None:
    cls.__dict__["count"].exposure = FieldExposure(persist="client", client=True)


def _add_field_on_base(cls: type) -> None:
    declare(cls.__mro__[1], "from_base", state(0))


def _bump_schema_version(cls: type) -> None:
    cls.exposure_schema_version = 7


def _replace_providers(cls: type) -> None:
    cls._djust_context_providers = (
        ProviderContract("tests.added", rendered=frozenset({"added_by_provider"})),
    )


def _rebase(cls: type) -> None:
    class Extra:
        extra = state(0)

    Extra.extra.__set_name__(Extra, "extra")
    cls.__bases__ = (Extra,) + cls.__bases__


MUTATIONS: Dict[str, Callable[[type], None]] = {
    "a field is added": _add_field,
    "a field is removed": _remove_field,
    "a field is replaced by a property": _replace_with_property,
    "a field is redeclared with another grant": _regrant,
    "a descriptor's exposure is reassigned": _rebind_exposure_in_place,
    "a base class gains a field": _add_field_on_base,
    "the schema version is bumped": _bump_schema_version,
    "the provider tuple is replaced": _replace_providers,
    "the bases are reassigned": _rebase,
}


def _mutable_class() -> type:
    base = type("MixinCopy", (_Mixin,), {"__module__": MODULE})
    return type(
        "Fresh",
        (base, LiveView),
        {
            "__module__": MODULE,
            "exposure_policy": "explicit",
            "template": "<div dj-root></div>",
            "count": state(0, persist="server"),
        },
    )


class _EqualByName(type(LiveView)):  # type: ignore[misc]
    """A metaclass under which two classes of one name are equal."""

    def __eq__(cls, other: Any) -> bool:
        return isinstance(other, type) and cls.__name__ == other.__name__

    def __hash__(cls) -> int:
        return hash(cls.__name__)


def _equal_by_name(grant: bool) -> type:
    class Named(LiveView, metaclass=_EqualByName):
        exposure_policy = "explicit"
        template = "<div dj-root></div>"
        secret = state("", client=grant)

        @event_handler()
        def only_when_granted(self, **kwargs: Any) -> None:
            pass

    if not grant:
        del Named.only_when_granted
    return Named


class TestHandlerPlans:
    """``_parameter_metadata._PLANS`` had the same lookup-by-equality."""

    def test_classes_a_metaclass_calls_equal_do_not_share_a_plan(self):
        from djust._internal.transport.parameter_metadata import _event_methods

        with_handler, without = _equal_by_name(True), _equal_by_name(False)
        assert with_handler == without and with_handler is not without
        assert "only_when_granted" in _event_methods(with_handler())
        assert "only_when_granted" not in _event_methods(without())
        # And the other way round: a handler that exists is not hidden.
        without, with_handler = _equal_by_name(False), _equal_by_name(True)
        assert "only_when_granted" not in _event_methods(without())
        assert "only_when_granted" in _event_methods(with_handler())

    def test_the_premise_a_table_keyed_by_the_class_conflates_them(self):
        """Why the tables are keyed by ``id()``: a dict keyed by the classes
        themselves answers for one with the other's entry. (Reverting
        ``_class_plan`` to that key makes the test above fail; checked when
        this was written.)"""
        from djust._internal.transport import parameter_metadata as _parameter_metadata

        with_handler, without = _equal_by_name(True), _equal_by_name(False)
        assert {with_handler: "first"}.get(without) == "first"
        # The table is cleared when it reaches _PLAN_LIMIT; start empty so the
        # two plans below cannot be split by that clear (a whole-suite run
        # filled the table: main-health 2026-11-13, #4072).
        _parameter_metadata._PLANS.clear()
        _parameter_metadata._event_methods(with_handler())
        _parameter_metadata._event_methods(without())
        keys = [k for k in _parameter_metadata._PLANS if k[0] in (id(with_handler), id(without))]
        assert len(keys) == 2 and all(type(k[0]) is int for k in _parameter_metadata._PLANS)


class TestContractCache:
    def test_an_unchanged_class_is_compiled_once(self):
        cls = new_view_class()
        first = ExposureContract.from_view_class(cls)
        assert ExposureContract.from_view_class(cls) is first
        assert provider_contracts_for(cls) is provider_contracts_for(cls)
        assert summary(cls) == uncached(cls)

    @pytest.mark.parametrize("label", sorted(MUTATIONS))
    def test_a_class_changed_after_creation_is_compiled_again(self, label):
        cls = _mutable_class()
        before = summary(cls)
        MUTATIONS[label](cls)
        after = summary(cls)
        assert after == uncached(cls), f"stale contract after: {label}"
        assert after != before, f"{label} changes nothing the contract says"

    @pytest.mark.parametrize("label", sorted(MUTATIONS))
    def test_without_the_freshness_check_each_change_would_be_missed(self, label, monkeypatch):
        """The sibling: with ``fresh()`` forced true the old contract is served,
        so the test above is exercising the check and not a recompile."""
        cls = _mutable_class()
        before = summary(cls)
        monkeypatch.setattr(_exposure._ClassFacts, "fresh", lambda self: True)
        MUTATIONS[label](cls)
        assert summary(cls) == before

    def test_a_removed_field_still_fails_an_older_contract(self):
        """``project_view`` re-reads the declarations so a compiled contract
        cannot read a field that was removed or replaced. The cache must not
        turn that into "compare the cached contract with itself"."""
        cls = new_view_class()
        held = ExposureContract.from_view_class(cls)
        view = cls()
        assert held.project_view(view, "server") == {"count": 0}
        cls.count = property(lambda self: "SECRET")
        with pytest.raises(ExposureError, match="no longer match"):
            held.project_view(view, "server")

    def test_classes_built_at_run_time_do_not_share_an_entry(self):
        first = new_view_class(count=state(0, persist="server"))
        second = new_view_class(count=state(0, persist="client", client=True))
        assert first.__qualname__ == second.__qualname__ and first.__module__ == second.__module__
        assert ExposureContract.from_view_class(first).fields["count"].persist == "server"
        assert ExposureContract.from_view_class(second).fields["count"].persist == "client"

    def test_a_subclass_has_its_own_contract_and_follows_its_base(self):
        base = new_view_class(count=state(0))
        child = type("Child", (base,), {"__module__": MODULE, "extra": state(1, persist="server")})
        assert set(ExposureContract.from_view_class(base).fields) == {"count"}
        assert set(ExposureContract.from_view_class(child).fields) == {"count", "extra"}
        declare(base, "later", state(2))
        assert set(ExposureContract.from_view_class(child).fields) == {"count", "extra", "later"}
        assert set(ExposureContract.from_view_class(base).fields) == {"count", "later"}

    def test_an_instance_attribute_cannot_reach_the_contract(self):
        cls = new_view_class()
        view = cls()
        before = summary(cls)
        view.__dict__["count"] = "instance value"
        view.__dict__["exposure_schema_version"] = 99
        view.__dict__["_djust_context_providers"] = ()
        view.added = state(0, persist="client", client=True)
        assert summary(type(view)) == before == uncached(cls)

    def test_a_failed_compile_is_not_kept(self):
        base = new_view_class(count=state(0, persist="server"))
        child = type("Child", (base,), {"__module__": MODULE})
        for _ in range(2):
            with pytest.raises(ExposureError, match="Inherited exposure grants"):
                ExposureContract.from_view_class(child)
        declare(child, "count", state(0, persist="server"))
        assert ExposureContract.from_view_class(child).fields["count"].persist == "server"

    def test_a_version_override_is_kept_apart(self):
        cls = new_view_class()
        default = ExposureContract.from_view_class(cls)
        other = ExposureContract.from_view_class(cls, version=5)
        assert (default.version, other.version) == (1, 5) and default.schema != other.schema
        assert ExposureContract.from_view_class(cls, version=5) is other
        with pytest.raises(ExposureError):
            ExposureContract.from_view_class(cls, version=-1)

    def test_the_table_is_bounded(self, monkeypatch):
        monkeypatch.setattr(_exposure, "_FACTS_LIMIT", 4)
        classes = [new_view_class() for _ in range(10)]
        for cls in classes:
            assert summary(cls) == uncached(cls)
        assert len(_exposure._FACTS) <= 4
        assert summary(classes[0]) == uncached(classes[0])

    def test_classes_a_metaclass_calls_equal_do_not_share_a_contract(self):
        """A metaclass may define ``__eq__`` / ``__hash__``. Two classes it
        calls equal are still two classes: looked up by equality, the second
        was handed the first one's contract, and a ``client=True`` grant on one
        became a grant on the other."""
        granted, withheld = _equal_by_name(True), _equal_by_name(False)
        assert granted == withheld and granted is not withheld
        assert ExposureContract.from_view_class(granted).fields["secret"].client is True
        second = ExposureContract.from_view_class(withheld)
        assert second.fields["secret"].client is False
        assert second is not ExposureContract.from_view_class(granted)
        # In the other order too, and for the provider manifest.
        withheld, granted = _equal_by_name(False), _equal_by_name(True)
        assert ExposureContract.from_view_class(withheld).fields["secret"].client is False
        assert ExposureContract.from_view_class(granted).fields["secret"].client is True
        assert summary(granted) == uncached(granted) != summary(withheld) == uncached(withheld)

    def test_without_the_identity_check_the_other_class_s_grant_is_served(self, monkeypatch):
        """The sibling: a table that trusts a hit (as one keyed by the class
        did) serves the first class's grant for the second."""
        monkeypatch.setattr(_exposure, "id", lambda cls: hash(cls), raising=False)
        monkeypatch.setattr(_exposure.ClassSnapshot, "is_for", lambda self, cls: True)
        granted, withheld = _equal_by_name(True), _equal_by_name(False)
        ExposureContract.from_view_class(granted)
        assert ExposureContract.from_view_class(withheld).fields["secret"].client is True

    @pytest.mark.parametrize("attribute", ["__qualname__", "__name__", "__module__"])
    def test_a_renamed_class_gets_a_new_owner_and_schema(self, attribute):
        """``__name__`` and ``__qualname__`` live in type slots, not in the
        class dictionary; the contract's owner and schema digest use them."""
        cls = new_view_class()
        before = ExposureContract.from_view_class(cls)
        setattr(cls, attribute, "Renamed" if attribute != "__module__" else "renamed.module")
        after = ExposureContract.from_view_class(cls)
        if attribute == "__name__":
            # The owner is module + qualname: a new ``__name__`` alone changes
            # nothing the contract says, cached or not.
            assert summary(cls) == uncached(cls)
            return
        assert after.owner != before.owner and after.schema != before.schema
        assert summary(cls) == uncached(cls)

    def test_a_value_whose_class_is_reassigned_fails_the_snapshot(self):
        """The class dictionary still holds the same object, so identity alone
        would call the snapshot fresh."""
        from djust._class_snapshot import ClassSnapshot

        class Before:
            pass

        class After:
            pass

        class Holder:
            held = Before()

        snapshot = ClassSnapshot(Holder)
        assert snapshot.fresh() and snapshot.is_for(Holder)
        Holder.__dict__["held"].__class__ = After
        assert not snapshot.fresh()
        assert not snapshot.is_for(type("Holder", (), {}))

    def test_the_uncached_compilers_have_one_caller_each(self):
        """Caching sits inside the two functions every caller already uses, so
        no call site can bypass it by naming the compiler directly."""
        callers: Dict[str, List[str]] = {"_compile": [], "_compile_provider_contracts": []}
        for path in PACKAGE.rglob("*.py"):
            if "tests" in path.parts:
                continue
            source = path.read_text()
            if "_compile" not in source:
                continue
            for function in ast.walk(ast.parse(source)):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(function):
                    if not isinstance(node, ast.Call):
                        continue
                    called = ast.unparse(node.func)
                    if called == "_compile_provider_contracts":
                        callers[called].append(
                            f"{path.relative_to(PACKAGE).as_posix()}:{function.name}"
                        )
                    elif called.endswith("._compile") and (
                        path == PACKAGE / "_internal/exposure/core.py"
                        or "ExposureContract" in called
                    ):
                        callers["_compile"].append(
                            f"{path.relative_to(PACKAGE).as_posix()}:{function.name}"
                        )
        assert sorted(set(callers["_compile"])) == ["_internal/exposure/core.py:from_view_class"]
        assert sorted(set(callers["_compile_provider_contracts"])) == [
            "_internal/exposure/core.py:provider_contracts_for"
        ]


# =====================================================================================
# 2. Request-scoped values: in change detection, out of everything else (#1786)
# =====================================================================================

TOKEN = {"value": "TOKEN-SENTINEL-0", "box": {"n": 0, "rows": [1]}}
SEEN: List[Any] = []


class Unserializable:
    def __str__(self) -> str:
        return "UNSERIALIZABLE-SENTINEL"


def request_processor(request):
    """The request, the user, a lazy value, an object, and values that change."""
    return {
        "request": request,
        "user": request.user,
        "lazy_user": SimpleLazyObject(lambda: request.user),
        "lazy_text": SimpleLazyObject(lambda: "lazy-text"),
        "thing": Unserializable(),
        "nonce": TOKEN["value"],
        "box": TOKEN["box"],
        "constant": "CONSTANT",
        "safe_constant": mark_safe("<u>S</u>"),
    }


class Scoped(LiveView):
    exposure_policy = "explicit"
    template = (
        "<div dj-root><p>{{ nonce }}</p><b>{{ box.n }}{% for r in box.rows %}-{{ r }}{% endfor %}</b>"
        "<i>{{ constant }}{{ safe_constant }}</i><s>{{ lazy_text }}{{ thing }}{{ user }}</s>"
        "<span>{{ count }}</span><em>{{ other }}</em></div>"
    )
    count = state(0, persist="server")
    other = state(0, persist="client", client=True)

    def mount(self, request, **kwargs):
        SEEN.append(self)

    def _get_context_processors(self):
        return [MODULE + ".request_processor"]

    @event_handler()
    def inc(self, **kwargs):
        self.count += 1

    @event_handler()
    def touch_other(self, **kwargs):
        self.other += 1

    @event_handler()
    def forced(self, **kwargs):
        self.count += 1
        self._force_full_html = True


def text(frame: Dict[str, Any]) -> str:
    return json.dumps(frame, sort_keys=True)


@pytest.fixture
def scoped(monkeypatch):
    TOKEN["value"], TOKEN["box"] = "TOKEN-SENTINEL-0", {"n": 0, "rows": [1]}
    SEEN.clear()
    return harness.counting(monkeypatch)


class TestRequestScopedChanges:
    pytestmark = ws

    async def test_a_changed_value_renders_and_an_unchanged_one_is_not_sent(self, scoped):
        key = await harness.new_session_key_async()
        with harness.ws_settings(MODULE):
            comm, mount = await harness.mount_view(Scoped, key)
            try:
                assert "TOKEN-SENTINEL-0" in mount["html"] and "CONSTANT" in mount["html"]
                await harness.event(comm, "inc")
                scoped.reset()
                # Nothing a processor supplies changed: only the view's key goes.
                # (``lazy_text`` is a lazy object over a string: it is not
                # fingerprinted, because its fingerprint would keep the object,
                # so it is sent on every turn and never reported, as before.)
                quiet = await harness.event(comm, "inc")
                assert scoped.sent == [["count", "lazy_text"]]
                assert scoped.changed == [["count"]]
                assert "TOKEN-SENTINEL" not in text(quiet)
                # A scalar a processor supplies changed: it is sent AND rendered.
                TOKEN["value"] = "TOKEN-SENTINEL-1"
                changed = await harness.event(comm, "inc")
                assert sorted(scoped.sent[-1]) == ["count", "lazy_text", "nonce"]
                assert sorted(scoped.changed[-1]) == ["count", "nonce"]
                assert "TOKEN-SENTINEL-1" in text(changed)
                # The same dict object, changed in place after it was
                # fingerprinted, deep inside: the fingerprint shares nothing
                # with it, so the change is seen.
                TOKEN["box"]["rows"].append(2)
                nested = await harness.event(comm, "touch_other")
                assert "box" in scoped.sent[-1] and "box" in scoped.changed[-1]
                assert "-2" in text(nested)
                # And back to quiet.
                scoped.reset()
                await harness.event(comm, "inc")
                assert scoped.sent == [["count", "lazy_text"]]
            finally:
                await comm.disconnect()

    async def test_before_the_change_a_changed_value_was_stored_but_not_rendered(
        self, scoped, monkeypatch
    ):
        """The behaviour this replaces, kept beside it: with the shortcut off
        every processor value is sent on every turn, none is ever a changed
        key, and the page keeps the old text."""
        key = await harness.new_session_key_async()
        with harness.shortcuts(monkeypatch, "request_scoped_changes"), harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(Scoped, key)
            try:
                await harness.event(comm, "inc")
                TOKEN["value"] = "TOKEN-SENTINEL-1"
                stale = await harness.event(comm, "inc")
                assert {"nonce", "constant", "box"} <= set(scoped.sent[-1])
                assert scoped.changed[-1] == ["count"]
                assert "TOKEN-SENTINEL-1" not in text(stale)
            finally:
                await comm.disconnect()

    async def test_a_forced_full_render_carries_the_changed_value(self, scoped):
        key = await harness.new_session_key_async()
        with harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(Scoped, key)
            try:
                await harness.event(comm, "inc")
                TOKEN["value"] = "TOKEN-SENTINEL-1"
                frame = await harness.event(comm, "forced")
                assert "TOKEN-SENTINEL-1" in text(frame)
            finally:
                await comm.disconnect()

    async def test_request_scoped_values_stay_out_of_everything_stored(self, scoped, caplog):
        """#1786, unchanged: the request, the user, lazy values and objects are
        not fingerprinted, kept, persisted, signed or logged. Only change
        DETECTION sees a processor's plain data, as a fingerprint."""
        # INFO and above. (DEBUG logs the rendered HTML, which holds whatever
        # the template prints; that is not this change's and not asserted.)
        caplog.set_level(logging.INFO)
        key = await harness.new_session_key_async()
        with harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(Scoped, key)
            try:
                frames = [await harness.event(comm, "inc")]
                TOKEN["value"] = "TOKEN-SENTINEL-1"
                frames.append(await harness.event(comm, "touch_other"))
                view = SEEN[-1]
                refs, fingerprints = view._prev_request_scoped
                # Kept apart from, and tied to, the ordinary bookkeeping.
                assert refs is view._prev_context_refs
                scoped_keys = set(view._context_processor_keys) | {"request"}
                assert {"user", "lazy_user", "lazy_text", "thing", "nonce", "box"} <= scoped_keys
                assert not scoped_keys & set(view._prev_context_refs)
                assert not scoped_keys & set(view._prev_context_immutables)
                assert not scoped_keys & set(view._prev_context_fingerprints)
                # Only plain data is fingerprinted; nothing lazy, no object.
                assert set(fingerprints) == {"nonce", "box", "constant", "safe_constant"}
                assert _leaves_are_values(fingerprints)
                # The snapshot that decides whether a turn renders ignores it.
                from djust.websocket import _snapshot_assigns

                assert "_prev_request_scoped" not in _snapshot_assigns(view)
                # Persisted server state: the declared field and nothing else.
                stored = json.dumps(
                    dict(await sync_to_async(SessionStore(key).load)()), default=str
                )
                for needle in (
                    "TOKEN-SENTINEL",
                    "CONSTANT",
                    "UNSERIALIZABLE",
                    "lazy-text",
                    "nonce",
                ):
                    assert needle not in stored
                # The signed client snapshot: the declared client field only.
                from djust._internal.exposure.snapshots import _SALT

                token = frames[-1]["state_snapshot_signed"]
                payload = json.loads(signing.TimestampSigner(salt=_SALT).unsign(token))
                assert payload["state"]["values"] == {"other": 1}
                # The debug projection.
                assert set(_exposure.explicit_debug_projection(view)) == {"count", "other"}
            finally:
                await comm.disconnect()
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "non-serializable value" not in logged
        assert "fingerprint truncated" not in logged
        for needle in ("TOKEN-SENTINEL", "UNSERIALIZABLE-SENTINEL", "lazy-text"):
            assert needle not in logged

    async def test_a_value_that_stops_being_data_is_forgotten(self, scoped, monkeypatch):
        """Data, then an object, then the same data again: the fingerprint is
        dropped while the value rides the sidecar, so the return is sent."""
        key = await harness.new_session_key_async()
        with harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(Scoped, key)
            try:
                await harness.event(comm, "inc")
                real = TOKEN["value"]
                TOKEN["value"] = Unserializable()
                await harness.event(comm, "inc")
                assert "nonce" not in SEEN[-1]._prev_request_scoped[1]
                TOKEN["value"] = real
                scoped.reset()
                await harness.event(comm, "inc")
                assert "nonce" in scoped.sent[-1]
            finally:
                await comm.disconnect()

    async def test_discarding_the_previous_render_discards_the_fingerprints(self, scoped):
        """They are believed only beside the ``_prev_context_refs`` they were
        stored with, so a site that resets that (the static render, a restore)
        resets these without knowing about them."""
        key = await harness.new_session_key_async()
        with harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(Scoped, key)
            try:
                await harness.event(comm, "inc")
                view = SEEN[-1]
                assert rust_bridge._trusted_request_scoped_fingerprints(
                    view, view._prev_context_refs
                )
                view._prev_context_refs = dict(view._prev_context_refs)  # a new dict
                assert (
                    rust_bridge._trusted_request_scoped_fingerprints(view, view._prev_context_refs)
                    is None
                )
                scoped.reset()
                await harness.event(comm, "inc")
                assert {"nonce", "constant", "box", "safe_constant"} <= set(scoped.sent[-1])
            finally:
                await comm.disconnect()


def _leaves_are_values(fingerprints: Dict[str, Any]) -> bool:
    """A fingerprint tree holds tags, types and exact scalar values: no object.

    What is kept is a digest of one (``bytes``, #3998), which holds less still."""
    allowed = (str, int, float, bool, type(None), type, bytes)

    def walk(node: Any) -> bool:
        if isinstance(node, tuple):
            return all(walk(child) for child in node)
        return isinstance(node, allowed)

    return all(walk(fingerprint) for fingerprint in fingerprints.values())


class Tabs(LiveComponent):
    class State(TypedState):
        active: str = "overview"

    template = "<p>{{ active }}</p>"

    @event_handler()
    def select(self, value: str = "", **kwargs: Any) -> None:
        self.state.active = value


def nonce_processor(request):
    return {"nonce": TOKEN["value"]}


class ScopedComponentPage(LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root><h1>{{ nonce }}</h1>{{ nav }}</div>"
    nav = Tabs()

    def mount(self, request, **kwargs):
        pass

    def _get_context_processors(self):
        return [MODULE + ".nonce_processor"]


class TestScopedComponentRender:
    pytestmark = ws

    async def _run(self, change: bool) -> Dict[str, Any]:
        TOKEN["value"] = "TOKEN-SENTINEL-0"
        key = await harness.new_session_key_async()
        with harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(ScopedComponentPage, key)
            try:
                await harness.event(comm, "select", {"component_id": "nav", "value": "a"})
                if change:
                    TOKEN["value"] = "TOKEN-SENTINEL-1"
                return await harness.event(comm, "select", {"component_id": "nav", "value": "b"})
            finally:
                await comm.disconnect()

    async def test_a_changed_processor_value_is_not_left_stale_by_the_scoped_patch(self):
        """The scoped component render sends a patch without a Rust sync, and
        without running the processors. It now runs them and takes the page
        render when one of their values changed."""
        frame = await self._run(change=True)
        assert "TOKEN-SENTINEL-1" in text(frame)

    async def test_an_unchanged_one_keeps_the_scoped_patch(self):
        frame = await self._run(change=False)
        assert "TOKEN-SENTINEL" not in text(frame) and legacy_type(frame) == "patch"

    async def test_without_the_check_the_value_stays_stale(self, monkeypatch):
        with harness.shortcuts(monkeypatch, "request_scoped_changes"):
            frame = await self._run(change=True)
        assert "TOKEN-SENTINEL-1" not in text(frame)


# =====================================================================================
# 3. ``_is_json_serializable`` answers by type
# =====================================================================================


class Colour(enum.IntEnum):
    RED = 1


class Label(str):
    pass


@dataclass
class Point:
    x: int = 1


Pair = namedtuple("Pair", "a b")

CORPUS: List[Any] = [
    None,
    True,
    0,
    1.5,
    float("nan"),
    "text",
    b"bytes",
    bytearray(b"x"),
    Colour.RED,
    Label("x"),
    mark_safe("<b>"),
    [],
    [1, "a", None],
    [1, object()],
    (1, 2),
    (1, {3}),
    Pair(1, 2),
    {},
    {"a": 1},
    {"a": [1, {"b": None}]},
    {1: "int key"},
    {"a": object()},
    OrderedDict(a=1),
    defaultdict(list, a=[1]),
    {1, 2},
    frozenset({1}),
    object(),
    Point(),
    Decimal("1.5"),
    date(2026, 1, 1),
    uuid.UUID(int=1),
    range(3),
    iter([1]),
    (x for x in [1]),
    lambda: 1,
    int,
    Exception("x"),
    SimpleLazyObject(lambda: "lazy"),
    SimpleLazyObject(lambda: [1, 2]),
    SimpleLazyObject(lambda: object()),
    SimpleLazyObject(lambda: AnonymousUser()),
    lazy(lambda: "promise", str)(),
    AnonymousUser(),
    RequestFactory().get("/"),
    memoryview(b"x"),
    complex(1, 2),
    type("Dynamic", (), {})(),
    [[[[object()]]]],
    {"deep": {"er": {"est": (1, 2, [3, {"x": Decimal("1")}])}}},
]


_REAL_DUMPS = json.dumps


def _reference(value: Any) -> bool:
    """``_is_json_serializable`` as it was: the structural checks, then the probe."""
    if isinstance(value, (str, int, float, bool, type(None))):
        return True
    if isinstance(value, (list, tuple)):
        return all(_reference(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _reference(v) for k, v in value.items())
    try:
        _REAL_DUMPS(value)
        return True
    except (TypeError, ValueError, OverflowError):
        return False


class TestSerializableByType:
    @pytest.mark.parametrize("index", range(len(CORPUS)))
    def test_the_answer_is_the_probes_answer(self, index):
        value = CORPUS[index]
        assert context_module._is_json_serializable(value) is _reference(value)

    def test_the_corpus_reaches_the_shortcut_with_both_kinds(self, monkeypatch):
        """Not vacuous: the corpus has values the shortcut answers, and for
        every one of them the probe says False (it can never say True there)."""
        probed: List[Any] = []
        real = json.dumps

        def dumps(value: Any, *args: Any, **kwargs: Any) -> Any:
            probed.append(value)
            return real(value, *args, **kwargs)

        monkeypatch.setattr(_per_turn, "disabled", frozenset({"serializable_by_type"}))
        monkeypatch.setattr(context_module.json, "dumps", dumps)
        answers = [context_module._is_json_serializable(value) for value in CORPUS]
        assert len(probed) >= 20 and answers.count(True) >= 10
        for value in probed:
            with pytest.raises((TypeError, ValueError, OverflowError)):
                real(value)

    def test_a_wrong_answer_would_be_caught(self, monkeypatch):
        """The sibling: a shortcut that answered True fails the comparison."""
        monkeypatch.setattr(_per_turn, "on", lambda name: False)
        monkeypatch.setattr(
            context_module.json, "dumps", lambda value, *a, **k: "anything is serialisable"
        )
        wrong = [
            value
            for value in CORPUS
            if context_module._is_json_serializable(value) is not _reference(value)
        ]
        assert len(wrong) >= 20


# =====================================================================================
# 4. The ids under a changed attribute, and the reuse that was left out
# =====================================================================================


class LateWriter(LiveView):
    """``get_context_data`` writes into a declared list AFTER the post-event
    snapshot was taken. The Rust sync must fingerprint the list as it is when
    it is synced; the snapshot's fingerprint of the same object is older."""

    exposure_policy = "explicit"
    template = "<div dj-root><h1>{{ title }}</h1><p>{{ rows.0.label }}</p></div>"
    title = state("a")
    rows = state(default_factory=list)

    def mount(self, request, **kwargs):
        self.rows = [{"label": "a"}]

    def _get_context_processors(self):
        return []

    def get_context_data(self, **kwargs):
        self.rows[0]["label"] = self.title.upper()
        return super().get_context_data(**kwargs)

    @event_handler()
    def retitle(self, value: str = "b", **kwargs):
        self.title = value


class TestTheSnapshotFingerprintIsNotReused:
    pytestmark = ws

    async def test_a_list_written_by_get_context_data_after_the_snapshot_renders(self):
        """Why the sync reuses the post-event snapshot's walk only when no
        application code runs in between (#3999). The handler changes only
        ``title``; the list is then changed by ``get_context_data``, between
        the snapshot and the sync. A sync that took the snapshot's fingerprint
        for the list would find it equal to the previous render's and never
        send the new label."""
        key = await harness.new_session_key_async()
        with harness.ws_settings(MODULE):
            comm, mount = await harness.mount_view(LateWriter, key)
            try:
                assert "<p" in mount["html"] and ">A<" in mount["html"]
                frame = await harness.event(comm, "retitle", {"value": "b"})
                patched = {p.get("text") for p in frame["patches"]}
                assert {"b", "B"} <= patched, frame
                frame = await harness.event(comm, "retitle", {"value": "c"})
                assert {"c", "C"} <= {p.get("text") for p in frame["patches"]}, frame
            finally:
                await comm.disconnect()


class Holder:
    def __init__(self, label: str) -> None:
        self.label = label


class LateInsert(LiveView):
    """``get_context_data`` puts a live object into the list after the snapshot:
    whether the list is plain data is decided when it is synced, not before."""

    exposure_policy = "explicit"
    template = "<div dj-root><p>{{ current.label }}</p><b>{{ n }}</b></div>"

    def mount(self, request, **kwargs):
        self.items = [{"plain": 1}]
        self.n = 0
        self._holder = Holder("first")

    def _get_context_processors(self):
        return []

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.n >= 2 and self._holder not in self.items:
            self.items.append(self._holder)
        context["current"] = self._holder
        return context

    @event_handler()
    def grow(self, **kwargs):
        self.n += 1
        self.items.append({"plain": self.n})
        self._holder.label = f"label {self.n}"


class TestPlainSubIds:
    pytestmark = ws

    async def _run(self, monkeypatch, *off: str) -> List[Dict[str, Any]]:
        key = await harness.new_session_key_async()
        with harness.shortcuts(monkeypatch, *off), harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(LateInsert, key)
            try:
                return [await harness.event(comm, "grow") for _ in range(4)]
            finally:
                await comm.disconnect()

    async def test_plainness_is_decided_on_the_object_being_synced(self, monkeypatch):
        """Turns 1-2 the list is plain and the object's new label is not found
        (as before: an attribute write on an object is not seen). From turn 2
        the list holds the object, so its id is collected again and the label
        renders. On and off agree on every turn."""
        now = await self._run(monkeypatch)
        off = await self._run(monkeypatch, "plain_sub_ids")
        strip = lambda frames: [{k: v for k, v in f.items() if k != "ref"} for f in frames]  # noqa: E731
        assert strip(now) == strip(off)
        assert "label 4" in text(now[3]), "the object under the list was not found"

    def test_only_a_converted_value_skips_the_walk(self):
        """The rule, at its source: the skip is taken only inside the branch
        that saw ``fingerprint_and_convert`` convert the very value, and the
        attribute's own id is added first."""
        source = (PACKAGE / "mixins" / "rust_bridge.py").read_text()
        start = source.index('plain_on = _per_turn.on("plain_sub_ids")')
        block = source[start : source.index("context = {}", start)]
        skip = block.index("continue", block.index("if ctx_key in converted_by_fp:"))
        assert block.index("_fp_of(ctx_key, val, convert=True)") < skip
        assert block.index("changed_sub_ids.add(id(val))") < skip
        assert block.index("full_context[ctx_key] is val") < skip
        assert block.rindex("_collect_sub_ids(val, changed_sub_ids)") > skip


# =====================================================================================
# The post-event snapshot's walks, reused by the Rust sync (#3999)
# =====================================================================================
#
# Since #3999 the sync takes the post-event snapshot's walk of a container (its
# fingerprint, and whether it is plain data) instead of walking it again, when
# nothing but the framework runs between the two (``_snapshot_walks_for_sync``).
# Each test changes a list on one side of the snapshot or the other and checks
# that the browser hears about it, with the shortcut on and with it off.


class ShortList(LiveView):
    """The framework's own context methods only: the sync reuses the walks."""

    exposure_policy = "explicit"
    template = "<div dj-root><h1>{{ title }}</h1><p>{{ rows.0.label }}</p></div>"
    title = state("a")
    rows = state(default_factory=list)

    def mount(self, request, **kwargs):
        self.rows = [{"label": "a"}]

    def _get_context_processors(self):
        return []

    @event_handler()
    def relabel(self, value: str = "b", **kwargs):
        self.rows[0]["label"] = value

    @event_handler()
    def retitle(self, value: str = "b", **kwargs):
        self.title = value


class RenderOnlyWriter(ShortList):
    """``get_render_only_context`` writes into the list after the snapshot."""

    title = state("a")
    rows = state(default_factory=list)

    def get_render_only_context(self):
        self.rows[0]["label"] = self.title.upper()
        return {}


class PropertyTemplateWriter(ShortList):
    """A ``template`` property runs during the render, after the snapshot."""

    title = state("a")
    rows = state(default_factory=list)

    @property
    def template(self):
        self.rows[0]["label"] = self.title.upper()
        return "<div dj-root><h1>{{ title }}</h1><p>{{ rows.0.label }}</p></div>"


class ResetIdsWriter(ShortList):
    """``reset_unique_ids`` (called while the explicit context is built) writes
    into the list before ``super()`` (#3999 review)."""

    title = state("a")
    rows = state(default_factory=list)

    def reset_unique_ids(self):
        self.rows[0]["label"] = self.title.upper()
        return super().reset_unique_ids()


class ClearProvidersWriter(ShortList):
    """``clear_context_providers``, the other method that context build calls."""

    title = state("a")
    rows = state(default_factory=list)

    def clear_context_providers(self):
        self.rows[0]["label"] = self.title.upper()
        return super().clear_context_providers()


class RenderWithDiffWriter(ShortList):
    """The render entry point itself, overridden before the sync runs."""

    title = state("a")
    rows = state(default_factory=list)

    def render_with_diff(self, *args, **kwargs):
        self.rows[0]["label"] = self.title.upper()
        return super().render_with_diff(*args, **kwargs)


@contextmanager
def writing_wrapper(view, step, turn):
    """A ``sync_turn_wrapper`` that writes into the list as the render step opens."""
    if step == "render" and isinstance(view, ShortList):
        view.rows[0]["label"] = view.title.upper()
    yield


async def _relabel_frames(
    view_class: type, events: List[Any], *off: str, wrapper: Any = None
) -> List[Dict[str, Any]]:
    from djust.config import config

    key = await harness.new_session_key_async()
    with harness.shortcuts(_MONKEY["patch"], *off), harness.ws_settings(MODULE):
        if wrapper is not None:
            config.set("sync_turn_wrapper", wrapper)  # ws_settings resets the config after
        comm, _mount = await harness.mount_view(view_class, key)
        try:
            return [await harness.event(comm, name, params) for name, params in events]
        finally:
            await comm.disconnect()


_MONKEY: Dict[str, Any] = {}


@pytest.fixture
def monkey(monkeypatch):
    _MONKEY["patch"] = monkeypatch
    yield monkeypatch
    _MONKEY.clear()


def _patched_texts(frames: List[Dict[str, Any]]) -> List[set]:
    return [{p.get("text") for p in frame.get("patches", [])} for frame in frames]


class TestSnapshotWalksBothSides:
    pytestmark = ws

    async def test_a_change_before_the_snapshot_is_sent(self, monkey):
        """The handler changes the list in place: the snapshot sees it, the sync
        takes the snapshot's fingerprint and sends the new label."""
        events = [("relabel", {"value": "b"}), ("relabel", {"value": "c"})]
        now = await _relabel_frames(ShortList, events)
        off = await _relabel_frames(ShortList, events, "snapshot_fingerprints")
        assert _patched_texts(now) == _patched_texts(off) == [{"b"}, {"c"}]

    async def test_an_unchanged_list_is_not_sent_on_the_snapshot_s_word(self, monkey):
        """The other half of the same rule: a turn that changes only the title
        does not send the list, with or without the shortcut."""
        counts = harness.counting(monkey)
        await _relabel_frames(ShortList, [("retitle", {"value": "b"})])
        assert counts.sent[-1] == ["title"]
        assert counts.get("fingerprint.sync.calls", 0) == 0, "the walk was not reused"

    @pytest.mark.parametrize(
        "view_class",
        [
            RenderOnlyWriter,
            PropertyTemplateWriter,
            ResetIdsWriter,
            ClearProvidersWriter,
            RenderWithDiffWriter,
        ],
        ids=["render_only", "template", "reset_unique_ids", "clear_providers", "render_with_diff"],
    )
    async def test_a_change_after_the_snapshot_is_sent(self, monkey, view_class):
        """Application code that runs between the snapshot and the sync writes
        into the list. The sync walks it again and sends the new label."""
        events = [("retitle", {"value": "b"}), ("retitle", {"value": "c"})]
        now = await _relabel_frames(view_class, events)
        off = await _relabel_frames(view_class, events, "snapshot_fingerprints")
        assert _patched_texts(now) == _patched_texts(off)
        assert {"b", "B"} <= _patched_texts(now)[0], now
        assert {"c", "C"} <= _patched_texts(now)[1], now

    async def test_a_change_made_by_the_sync_turn_wrapper_is_sent(self, monkey):
        events = [("retitle", {"value": "b"}), ("retitle", {"value": "c"})]
        now = await _relabel_frames(ShortList, events, wrapper=writing_wrapper)
        off = await _relabel_frames(
            ShortList, events, "snapshot_fingerprints", wrapper=writing_wrapper
        )
        assert _patched_texts(now) == _patched_texts(off)
        assert {"b", "B"} <= _patched_texts(now)[0], now
        assert {"c", "C"} <= _patched_texts(now)[1], now

    async def test_the_stale_walk_is_served_when_the_window_check_is_skipped(self, monkey):
        """The window check is what the test above relies on: without it, the
        snapshot's fingerprint of the list (written after it) is served and
        the label never changes in the browser."""
        from djust.change_detection import ChangedKeys

        def trusting(view: Any, changed_keys: Any, preloaded_context: Any) -> Any:
            return changed_keys.fingerprints if type(changed_keys) is ChangedKeys else None

        monkey.setattr(rust_bridge, "_snapshot_walks_for_sync", trusting)
        frames = await _relabel_frames(RenderOnlyWriter, [("retitle", {"value": "b"})])
        assert "B" not in _patched_texts(frames)[0]


class TestSnapshotWalksWhen:
    """``_snapshot_walks_for_sync`` answers None in every case it must."""

    @staticmethod
    def _keys(turn: Any = None) -> Any:
        from djust.change_detection import ChangedKeys

        keys = ChangedKeys({"rows"})
        keys.fingerprints = {1: ([], ("L", ()), True)}
        keys.turn = weakref.ref(turn) if turn is not None else None
        return keys

    @staticmethod
    def _turn() -> Any:
        from djust.turns import Turn

        return Turn("event", "ws")

    def _in_turn(self, turn: Any, call: Callable[[], Any]) -> Any:
        from djust import turns

        turn._open = True  # as ``run_turn`` leaves it while the turn runs
        token = turns._current_turn.set(weakref.ref(turn))
        try:
            return call()
        finally:
            turns._current_turn.reset(token)

    def test_the_same_turn_and_the_framework_s_methods(self):
        turn = self._turn()
        keys = self._keys(turn)
        view = ShortList()
        got = self._in_turn(turn, lambda: rust_bridge._snapshot_walks_for_sync(view, keys, None))
        assert got is keys.fingerprints

    def test_another_turn(self):
        keys = self._keys(self._turn())
        other = self._turn()
        view = ShortList()
        assert (
            self._in_turn(other, lambda: rust_bridge._snapshot_walks_for_sync(view, keys, None))
            is None
        )
        assert rust_bridge._snapshot_walks_for_sync(view, keys, None) is None  # no turn

    def test_a_plain_set_a_preloaded_context_or_the_shortcut_off(self, monkeypatch):
        turn = self._turn()
        keys = self._keys(turn)
        view = ShortList()

        def ask(changed: Any, preloaded: Any = None) -> Any:
            return self._in_turn(
                turn, lambda: rust_bridge._snapshot_walks_for_sync(view, changed, preloaded)
            )

        assert ask(set(keys)) is None  # ``set_changed_keys`` builds a new set
        assert ask(keys, {"rows": []}) is None
        with harness.shortcuts(monkeypatch, "snapshot_fingerprints"):
            assert ask(keys) is None
        assert ask(keys) is keys.fingerprints

    @pytest.mark.parametrize(
        "override",
        [
            {"get_context_data": lambda self, **kw: super(type(self), self).get_context_data(**kw)},
            {"get_render_only_context": lambda self: {}},
            {"_get_streams_context": lambda self: {}},
            {"_get_upload_context": lambda self: {}},
            {"reset_unique_ids": lambda self: None},
            {"clear_context_providers": lambda self: None},
            {"render_with_diff": lambda self, *a, **kw: None},
        ],
        ids=[
            "get_context_data",
            "get_render_only_context",
            "streams",
            "uploads",
            "reset_unique_ids",
            "clear_context_providers",
            "render_with_diff",
        ],
    )
    def test_an_application_override_in_the_window(self, override):
        turn = self._turn()
        keys = self._keys(turn)
        cls = type("Overriding", (ShortList,), {"__module__": MODULE, **override})
        view = cls()
        assert (
            self._in_turn(turn, lambda: rust_bridge._snapshot_walks_for_sync(view, keys, None))
            is None
        )

    def test_a_template_property(self):
        turn = self._turn()
        keys = self._keys(turn)
        view = PropertyTemplateWriter()
        assert (
            self._in_turn(turn, lambda: rust_bridge._snapshot_walks_for_sync(view, keys, None))
            is None
        )


class TestPlainByTheSnapshot:
    pytestmark = ws

    async def test_an_object_added_before_the_snapshot_is_walked_for_ids(self, monkeypatch):
        """``adopt`` puts a live object into the list in the handler: the
        snapshot's walk says the list is not plain, the ids under it are
        collected, and the object's new label renders. ``cell`` changes a plain
        list: no id walk, and the object's label (not under the list) is not
        re-sent, exactly as with the shortcuts off."""
        from djust.tests.test_per_turn_oracle import HELD_SCRIPT, HeldThing

        async def run(*off: str) -> List[Dict[str, Any]]:
            key = await harness.new_session_key_async()
            with (
                harness.shortcuts(monkeypatch, *off),
                harness.ws_settings("djust.tests.test_per_turn_oracle"),
            ):
                comm, _mount = await harness.mount_view(HeldThing, key)
                try:
                    return [await harness.event(comm, step[1]) for step in HELD_SCRIPT]
                finally:
                    await comm.disconnect()

        with monkeypatch.context() as spies:
            counts = harness.counting(spies)
            now = await run()
            walked_now = counts.get("collect_sub_ids.calls", 0)
        off = await run("snapshot_fingerprints", "plain_sub_ids")
        strip = lambda frames: [{k: v for k, v in f.items() if k != "ref"} for f in frames]  # noqa: E731
        assert strip(now) == strip(off)
        write, cell, adopt, again, write_again = (text(frame) for frame in now)
        assert "a!" not in write and "a!?" not in cell, "an object write was found unasked"
        assert "a!?#" in adopt, "the object put into the list before the snapshot was missed"
        assert "a!?#%" in again
        # Only the turns whose list holds the object walk it for ids.
        assert walked_now == 2


# =====================================================================================
# Item-level list deltas to Rust (#4325)
# =====================================================================================
#
# A list the handler changed in a few rows is sent to Rust as those rows. The
# rows are found by comparing the pre- and post-event snapshot walks, and the
# delta is applied only when the pre-event walk is what the last sync kept, so
# Rust is known to hold the list as it was before the handler.


def _grid(n: int = 40) -> List[Dict[str, Any]]:
    return [{"id": i, "label": f"r{i}"} for i in range(n)]


class Grid(LiveView):
    exposure_policy = "explicit"
    template = (
        "<div dj-root><h1>{{ title }}</h1><ul>{% for r in rows %}"
        '<li id="r{{ r.id }}">{% if r.id %}{{ r.label }}{% else %}zero {{ r.label }}{% endif %}</li>'
        "{% endfor %}</ul></div>"
    )
    title = state("t")
    rows = state(default_factory=list)

    def mount(self, request, **kwargs):
        self.rows = _grid()

    def _get_context_processors(self):
        return []

    @event_handler()
    def one(self, i: int = 0, label: str = "x", **kwargs):
        self.rows[i]["label"] = label

    @event_handler()
    def quiet(self, i: int = 0, label: str = "x", **kwargs):
        # Changed, but this turn renders nothing: the next turn's pre-event
        # walk is then NOT what Rust holds.
        self.rows[i]["label"] = label
        self._skip_render = True

    @event_handler()
    def replace_row(self, i: int = 0, label: str = "x", **kwargs):
        self.rows[i] = {"id": i, "label": label}

    @event_handler()
    def many(self, **kwargs):
        for row in self.rows[:20]:
            row["label"] += "+"

    @event_handler()
    def grow(self, **kwargs):
        self.rows.append({"id": len(self.rows), "label": "new"})

    @event_handler()
    def rebind(self, i: int = 0, label: str = "x", **kwargs):
        rows = [dict(row) for row in self.rows]
        rows[i]["label"] = label
        self.rows = rows

    @event_handler()
    def unsafe(self, i: int = 0, **kwargs):
        self.rows[i]["label"] = mark_safe("<b>bold</b>")

    @event_handler()
    def plain_markup(self, i: int = 0, **kwargs):
        self.rows[i]["label"] = "<b>bold</b>"


class LateGrid(Grid):
    """``get_context_data`` changes a row after the snapshot: no delta."""

    title = state("t")
    rows = state(default_factory=list)

    def get_context_data(self, **kwargs):
        self.rows[1]["label"] = "late " + self.title
        return super().get_context_data(**kwargs)

    @event_handler()
    def retitle(self, value: str = "u", **kwargs):
        self.title = value
        self.rows[2]["label"] = "early " + value


class SignedZeros(LiveView):
    """Rows whose floats go from ``0.0`` to ``-0.0`` (#4325 review): equal as
    floats, different on the page."""

    __module__ = MODULE
    exposure_policy = "explicit"
    template = (
        "<div dj-root><ul>{% for r in rows %}"
        '<li id="r{{ r.id }}">{{ r.v }}|{{ r.n.v }}|{{ r.label }}</li>'
        "{% endfor %}</ul></div>"
    )
    rows = state(default_factory=list)

    def mount(self, request, **kwargs):
        self.rows = [{"id": i, "v": 0.0, "n": {"v": 0.0}, "label": "r%d" % i} for i in range(20)]

    def _get_context_processors(self):
        return []

    @event_handler()
    def flip(self, nested: bool = False, **kwargs):
        if nested:
            self.rows[0]["n"]["v"] = -0.0
        else:
            self.rows[0]["v"] = -0.0
        self.rows[1]["label"] = "changed"


async def _grid_run(view_class: type, events: List[Any], monkeypatch: Any, *off: str):
    """Frames for *events*, the page HTML Rust holds after them, and the counts."""
    with monkeypatch.context() as spies:
        counts = harness.counting(spies)
        key = await harness.new_session_key_async()
        with harness.shortcuts(monkeypatch, *off), harness.ws_settings(MODULE):
            comm, _mount = await harness.mount_view(view_class, key)
            try:
                frames = [await harness.event(comm, name, params) for name, params in events]
                view = counts.view
                html = await sync_to_async(lambda: view._rust_view.render())()
            finally:
                await comm.disconnect()
    return frames, html, counts


def _strip(frames: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {k: v for k, v in f.items() if k not in ("ref", "timing", "performance")} for f in frames
    ]


class TestListItemDeltas:
    pytestmark = ws

    async def _both(self, view_class: type, events: List[Any], monkeypatch: Any):
        now = await _grid_run(view_class, events, monkeypatch)
        off = await _grid_run(view_class, events, monkeypatch, "list_item_deltas")
        assert _strip(now[0]) == _strip(off[0]), "the delta changed a frame"
        assert now[1] == off[1], "Rust holds a different page with the delta"
        return now, off

    async def test_one_row_changed_in_the_handler_is_sent_as_that_row(self, monkeypatch):
        events = [("one", {"i": 5, "label": "five"}), ("one", {"i": 0, "label": "nil"})]
        now, off = await self._both(Grid, events, monkeypatch)
        assert "five" in text(now[0][0]) and "zero nil" in text(now[0][1])
        assert now[2]["update_state_items.calls"] == 2
        assert now[2]["update_state_items.rows"] == 2
        assert off[2].get("update_state_items.calls", 0) == 0
        assert now[2]["update_state.bytes"] < off[2]["update_state.bytes"]

    @pytest.mark.parametrize("nested", [False, True], ids=["field", "nested"])
    async def test_a_float_turned_negative_zero_is_a_row_change(self, monkeypatch, nested):
        """``-0.0 == 0.0``, but it renders ``-0.0``: the row holding it must
        be sent too, or Rust keeps ``0.0`` (#4325 review)."""
        now, _off = await self._both(SignedZeros, [("flip", {"nested": nested})], monkeypatch)
        assert "-0.0" in now[1]
        assert now[2]["update_state_items.rows"] == 2

    async def test_a_replaced_row_object_is_a_row_change(self, monkeypatch):
        now, _off = await self._both(Grid, [("replace_row", {"i": 7, "label": "s"})], monkeypatch)
        assert now[2]["update_state_items.rows"] == 1

    async def test_a_change_rust_never_saw_is_not_lost(self, monkeypatch):
        """A skipped turn changed row 3; the next turn changes row 4. The
        pre-event walk of that turn is not what the last sync kept, so the
        list goes whole and both rows render."""
        events = [("quiet", {"i": 3, "label": "three"}), ("one", {"i": 4, "label": "four"})]
        now, _off = await self._both(Grid, events, monkeypatch)
        assert "three" in text(now[0][1]) and "four" in text(now[0][1])
        assert now[2].get("update_state_items.calls", 0) == 0

    @pytest.mark.parametrize(
        "event",
        [("many", {}), ("grow", {}), ("rebind", {"i": 2, "label": "re"})],
        ids=["many_rows", "length", "rebound"],
    )
    async def test_the_list_goes_whole(self, monkeypatch, event):
        now, _off = await self._both(Grid, [event], monkeypatch)
        assert now[2].get("update_state_items.calls", 0) == 0

    async def test_a_safe_string_row_goes_whole_and_plain_markup_is_escaped(self, monkeypatch):
        events = [("unsafe", {"i": 6}), ("plain_markup", {"i": 6}), ("one", {"i": 6})]
        now, _off = await self._both(Grid, events, monkeypatch)
        assert '"tag": "b"' in text(now[0][0]), "the SafeString row lost its markup"
        assert '"tag": "b"' not in text(now[0][1]), "plain markup in a row rendered as HTML"
        assert "<b>bold</b>" in text(now[0][1])
        # The SafeString turn and the one after it (its pre walk is not plain)
        # go whole; only the last is a delta.
        assert now[2]["update_state_items.calls"] == 1

    async def test_a_row_changed_after_the_snapshot_goes_whole(self, monkeypatch):
        now, _off = await self._both(LateGrid, [("retitle", {"value": "v"})], monkeypatch)
        assert "late v" in text(now[0][0]) and "early v" in text(now[0][0])
        assert now[2].get("update_state_items.calls", 0) == 0


def test_update_state_items_refuses_and_changes_nothing():
    from djust._rust import RustLiveView

    view = RustLiveView("{% for r in rows %}{{ r }},{% endfor %}|{{ name }}")
    view.update_state({"rows": [1, 2, 3], "name": "n"})
    assert view.update_state_items("rows", [1], [20]) is True
    assert view.render().startswith("1,20,3,")
    assert view.update_state_items("missing", [0], [9]) is False
    assert view.update_state_items("name", [0], [9]) is False
    assert view.update_state_items("rows", [3], [9]) is False
    assert view.update_state_items("rows", [0, 1], [9]) is False
    assert view.update_state_items("rows", [0, 3], [7, 9]) is False
    assert view.render().startswith("1,20,3,")
