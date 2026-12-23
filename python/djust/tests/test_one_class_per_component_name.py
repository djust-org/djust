"""Each stateless component name exists in one package.

Seventeen classes of ``djust.components.ui`` had a namesake in
``djust.components.components`` with other arguments and other markup. They are
gone from ``ui``, and importing one names the replacement.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

import djust.components.components as components
import djust.components.ui as ui
from djust._removed_settings import _UI_DUPLICATES, _UI_SAME_MARKUP
from djust.components.components import Icon
from djust.components.icons import render_icon

GUIDE = Path(__file__).parents[3] / "docs/website/guides/migrating-to-2.0.md"


def test_no_name_is_in_both_packages() -> None:
    def classes(module: object) -> set[str]:
        return {name for name, _ in inspect.getmembers(module, inspect.isclass)}

    assert classes(ui) & classes(components) <= {"Any"}


@pytest.mark.parametrize("name", sorted(_UI_DUPLICATES))
def test_importing_a_removed_class_names_its_replacement(name: str) -> None:
    assert inspect.isclass(getattr(components, name))
    with pytest.raises(ImportError) as raised:
        exec(f"from djust.components.ui import {name}", {})
    message = str(raised.value)
    assert f"Import {name} from djust.components.components" in message
    assert _UI_DUPLICATES[name] in message


@pytest.mark.parametrize("name", sorted(_UI_SAME_MARKUP))
def test_the_class_with_the_old_markup_exists(name: str) -> None:
    replacement = _UI_SAME_MARKUP[name].partition("(")[0]
    assert inspect.isclass(getattr(ui, replacement))


def test_the_migration_guide_has_a_row_for_every_class() -> None:
    section = GUIDE.read_text(encoding="utf-8").split("### One class per component name")[1]
    section = section.split("\n### ")[0]
    for name in _UI_DUPLICATES:
        assert f"| `{name}` |" in section, name


def test_an_unknown_name_is_an_ordinary_import_error() -> None:
    assert not hasattr(ui, "NoSuchComponent")


def test_icon_draws_the_svg_of_the_icon_tag() -> None:
    html = str(Icon("check", size="lg", custom_class="mine").render())
    assert html == render_icon("check", "lg", custom_class="mine")
    assert html.startswith("<svg ")


def test_icon_keeps_a_placeholder_for_a_name_its_set_does_not_have() -> None:
    html = str(Icon('x" onclick="y', custom_class='a" onclick="b').render())
    assert html.startswith("<span ") and 'data-icon="x&quot; onclick=&quot;y"' in html
    assert '" onclick="' not in html
