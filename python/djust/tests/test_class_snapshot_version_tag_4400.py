"""#4400: ``ClassSnapshot.fresh`` answers from CPython's type version tags.

The full check copies and compares every class dictionary in the MRO; a mount
ran it 14 times. Now an unchanged tag answers, and anything that moves the tag
(an attribute set or deleted on the class or a base, a ``__bases__`` change)
falls back to the full comparison. What a tag cannot see, a held object's
``__class__`` reassigned, is checked on the fast path too.
"""

from __future__ import annotations

import pytest

from djust import _class_snapshot
from djust._class_snapshot import ClassSnapshot
from djust._rust import type_version_tag


class _Held:
    pass


class _Other:
    pass


def _family():
    class Meta(type):
        pass

    class Base(metaclass=Meta):
        value = 1

    class Child(Base):
        held = _Held()

    return Meta, Base, Child


def _no_full_check(monkeypatch):
    def refuse(self):
        raise AssertionError("the full comparison ran")

    monkeypatch.setattr(ClassSnapshot, "_dicts_unchanged", refuse)


def test_an_unchanged_class_is_answered_by_its_tag(monkeypatch):
    _, _, Child = _family()
    snap = ClassSnapshot(Child)
    assert snap.tags
    _no_full_check(monkeypatch)
    assert snap.fresh()
    assert snap.fresh()


@pytest.mark.parametrize("where", ["child", "base", "meta"])
def test_an_attribute_set_on_the_class_a_base_or_the_metaclass_fails(where):
    Meta, Base, Child = _family()
    snap = ClassSnapshot(Child)
    target = {"child": Child, "base": Base, "meta": Meta}[where]
    target.added = object()
    assert not snap.fresh()


def test_a_deleted_attribute_fails():
    _, Base, Child = _family()
    snap = ClassSnapshot(Child)
    del Base.value
    assert not snap.fresh()


def test_a_bases_change_fails():
    class A:
        pass

    class B:
        pass

    class C(A):
        pass

    snap = ClassSnapshot(C)
    C.__bases__ = (B,)
    assert not snap.fresh()


def test_a_held_value_whose_class_is_reassigned_fails_on_the_fast_path(monkeypatch):
    _, _, Child = _family()
    snap = ClassSnapshot(Child)
    _no_full_check(monkeypatch)
    Child.__dict__["held"].__class__ = _Other
    assert not snap.fresh()


def test_a_value_set_back_to_itself_is_fresh_and_the_new_tag_is_adopted(monkeypatch):
    _, Base, Child = _family()
    snap = ClassSnapshot(Child)
    before = snap.tags
    Base.value = Base.__dict__["value"]  # same object: the tag moves, the dicts do not
    assert type_version_tag(Child) != before[0]
    assert snap.fresh()
    assert snap.tags != before
    _no_full_check(monkeypatch)
    assert snap.fresh()


def test_without_the_extension_every_check_is_the_full_comparison(monkeypatch):
    monkeypatch.setattr(_class_snapshot, "_type_version_tag", None)
    _, Base, Child = _family()
    snap = ClassSnapshot(Child)
    assert snap.tags == ()
    assert snap.fresh()
    Base.value = 2
    assert not snap.fresh()


def test_a_tag_is_never_reused():
    _, Base, Child = _family()
    seen = {type_version_tag(Child)}
    for n in range(50):
        setattr(Base, "x%d" % n, n)
        tag = type_version_tag(Child)
        assert tag not in seen
        seen.add(tag)
