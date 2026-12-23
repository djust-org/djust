"""``Divider``, ``Range`` and ``TextArea`` each have one renderer (#4002).

They had three: a PyO3 class from the ``djust_components`` crate, an inline ``template`` the
constructor fell back to when the crate refused a value, and a ``_render_custom`` per CSS
framework that no render reached. ``_render_custom``, a Python port of the crate's markup, is
the one that stayed. The other classes the crate drew are now only in
``djust.components.components``.

``fixtures/ui_simple_golden_4002.json`` pins every render. It was captured from the crate before
it was removed. The entries with a ``fix`` key differ from ``rust_html`` on purpose: an explicit
``id`` reached the base class, never the crate, which used ``name`` for the element's ``id`` and
the label's ``for``.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest
from django.utils.safestring import mark_safe

from djust.config import config

FIXTURE = Path(__file__).parent / "fixtures" / "ui_simple_golden_4002.json"
CASES: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]

MODULES = {
    "Divider": "divider",
    "Range": "range",
    "TextArea": "textarea",
}


def _value(raw: Any) -> Any:
    return mark_safe(raw["safe"]) if isinstance(raw, dict) else raw


def _render(case: dict[str, Any]) -> str:
    module = importlib.import_module(f"djust.components.ui.{MODULES[case['cls']]}_simple")
    cls = getattr(module, case["cls"])
    before = config.get("csp_strict", False)
    config.set("csp_strict", case["csp_strict"])
    try:
        return str(cls(**{k: _value(v) for k, v in case["kwargs"].items()}).render())
    finally:
        config.set("csp_strict", before)


def _case_id(case: dict[str, Any]) -> str:
    return f"{case['cls']}-{CASES.index(case)}"


@pytest.mark.parametrize("case", CASES, ids=[_case_id(c) for c in CASES])
def test_render_matches_the_golden(case: dict[str, Any]) -> None:
    assert _render(case) == case["html"]


def test_every_class_is_covered() -> None:
    assert {c["cls"] for c in CASES} == set(MODULES)
    assert len(CASES) >= 64


def test_the_intentional_differences_are_only_the_documented_fixes() -> None:
    fixed = [c for c in CASES if "fix" in c]
    assert {c["cls"] for c in fixed} == {"Range", "TextArea"}
    for case in fixed:
        explicit, name = case["kwargs"]["id"], case["kwargs"]["name"]
        rust = case["rust_html"]
        for attr in ("id", "for"):
            rust = rust.replace(f'{attr}="{name}"', f'{attr}="{explicit}"')
        assert case["html"] == rust


def test_the_crate_classes_are_gone() -> None:
    import djust._rust as native

    names = ["Alert", "Avatar", "Badge", "Button", "Card", "Divider", "Icon", "Modal"]
    names += ["Progress", "Range", "Spinner", "Switch", "TextArea", "Toast", "Tooltip"]
    for name in names:
        assert not hasattr(native, f"Rust{name}"), name


@pytest.mark.parametrize("name", sorted(MODULES))
def test_one_renderer(name: str) -> None:
    """No crate class, no inline template: ``_render_custom`` is the class's only renderer."""
    module = importlib.import_module(f"djust.components.ui.{MODULES[name]}_simple")
    cls = getattr(module, name)
    assert cls._rust_impl_class is None
    assert cls.template is None
    assert "_render_custom" in vars(cls)
    for legacy in ("_render_bootstrap", "_render_tailwind", "_render_plain"):
        assert not hasattr(cls, legacy), (name, legacy)
