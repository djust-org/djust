"""#4402: an owner's manifest handler table is kept while its inputs are unchanged.

The parameter-contract manifest goes out with every render frame. Its tables
were rebuilt from the class plan on each one; ``_handlers`` now reuses an
owner's table while the class plan, the declaration and the instance values
``_event_methods`` reads are the same objects.
"""

from __future__ import annotations

from djust import LiveView, event_handler, state
from djust._internal.transport import parameter_metadata as pm
from djust._internal.transport.parameter_metadata import (
    expand_parameter_manifest,
    parameter_contract_manifest,
)


class _View(LiveView):
    count = state(0)

    @event_handler()
    def bump(self, value: int = 0):
        self.count += value


def _table(view):
    return expand_parameter_manifest(parameter_contract_manifest(view))[0]["handlers"]


def test_unchanged_owner_reuses_its_table(monkeypatch):
    view = _View()
    first = pm._handlers(view)
    built = []
    real = pm._build_handlers
    monkeypatch.setattr(pm, "_build_handlers", lambda owner: built.append(owner) or real(owner))
    assert pm._handlers(view) == first
    view.count = 5  # state changes do not touch handler resolution
    assert pm._handlers(view) == first
    assert built == []


def test_a_cached_table_is_a_copy_each_time():
    view = _View()
    table = pm._handlers(view)
    table["bump"]["parameters"][0]["type"] = "CORRUPTED"
    assert pm._handlers(view)["bump"]["parameters"][0]["type"] == "int"


def test_the_cache_does_not_keep_its_owner_alive():
    import gc
    import weakref

    view = _View()

    @event_handler()
    def extra(value: str = ""):
        pass

    view.__dict__["extra"] = extra.__get__(view)  # a bound method held by its owner
    pm._handlers(view)
    ref = weakref.ref(view)
    del view
    gc.collect()
    assert ref() is None


def test_an_instance_assigned_handler_is_seen():
    view = _View()
    before = set(_table(view))
    assert "bump" in before and "extra" not in before

    @event_handler()
    def extra(value: str = ""):
        pass

    view.__dict__["extra"] = extra
    assert set(_table(view)) == before | {"extra"}
    del view.__dict__["extra"]
    assert set(_table(view)) == before


def test_shadowing_a_handler_on_the_instance_is_seen():
    view = _View()
    assert "bump" in _table(view)
    view.__dict__["bump"] = None
    assert "bump" not in _table(view)


def test_a_replaced_instance_handler_with_another_contract_is_seen():
    view = _View()

    @event_handler()
    def extra(value: int = 0):
        pass

    view.__dict__["extra"] = extra
    assert _table(view)["extra"]["parameters"][0]["type"] == "int"

    @event_handler()
    def extra(value: str = ""):  # noqa: F811 - the replacement under test
        pass

    view.__dict__["extra"] = extra
    assert _table(view)["extra"]["parameters"][0]["type"] == "str"


def test_a_class_change_is_seen(monkeypatch):
    view = _View()
    assert "added" not in _table(view)

    @event_handler()
    def added(self, value: int = 0):
        pass

    monkeypatch.setattr(_View, "added", added, raising=False)
    assert "added" in _table(view)


# --- The encoded manifest is kept per root ----------------------------------


def test_an_unchanged_root_reuses_its_encoded_manifest(monkeypatch):
    view = _View()
    first = parameter_contract_manifest(view)
    encoded = []
    real = pm._encode_manifest
    monkeypatch.setattr(pm, "_encode_manifest", lambda owners: encoded.append(1) or real(owners))
    view.count = 3
    assert parameter_contract_manifest(view) == first
    assert encoded == []


def test_a_returned_manifest_is_the_callers_own():
    view = _View()
    data = parameter_contract_manifest(view)
    data["contracts"].clear()
    data["digest"] = "CORRUPTED"
    again = parameter_contract_manifest(view)
    assert again["digest"] != "CORRUPTED" and again["contracts"]


def test_a_new_handler_on_the_instance_changes_the_manifest():
    view = _View()
    before = parameter_contract_manifest(view)

    @event_handler()
    def extra(value: str = ""):
        pass

    view.__dict__["extra"] = extra
    after = parameter_contract_manifest(view)
    assert after["digest"] != before["digest"]
    assert "extra" in expand_parameter_manifest(after)[0]["handlers"]


def test_a_registered_child_changes_the_manifest():
    view, child = _View(), _View()
    before = parameter_contract_manifest(view)
    view.__dict__["_child_views"] = {"kid": child}
    rows = expand_parameter_manifest(parameter_contract_manifest(view))
    assert [row["view_id"] for row in rows] == [None, "kid"]
    del view.__dict__["_child_views"]
    assert parameter_contract_manifest(view) == before


def test_the_manifest_cache_keeps_no_owner_alive():
    import gc
    import weakref

    view, child = _View(), _View()
    view.__dict__["_child_views"] = {"kid": child}
    parameter_contract_manifest(view)
    refs = [weakref.ref(view), weakref.ref(child)]
    del view, child
    gc.collect()
    assert [ref() for ref in refs] == [None, None]
