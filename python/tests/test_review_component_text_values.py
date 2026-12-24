"""Component classes accept numbers and lazy translations as text (UI-17).

``StatCard(value=1234)`` used to raise ``AttributeError: 'int' object has no attribute
'replace'`` because only strings can be escaped.
"""

import importlib
import inspect
import pkgutil

import pytest
from django.utils.translation import gettext_lazy

import djust.components.components as package

#: Parameters whose value is shown to people, whichever component has them.
TEXT_PARAMS = {
    "label", "title", "subtitle", "description", "message", "text", "value", "trend_value",
    "placeholder", "error", "helper", "legend", "separator", "action_label",
}  # fmt: skip

#: ``(class, parameter)`` pairs that parse the value, or only compare it, rather than show it.
PARSED = {
    ("CronInput", "value"),
    ("DependentSelect", "value"),
    ("Markdown", "text"),
    ("MarkdownEditor", "value"),
    ("TimePicker", "value"),
}


def _cases():
    for info in pkgutil.iter_modules(package.__path__):
        module = importlib.import_module("%s.%s" % (package.__name__, info.name))
        for name, cls in vars(module).items():
            if not (inspect.isclass(cls) and cls.__module__ == module.__name__):
                continue
            for param, spec in inspect.signature(cls.__init__).parameters.items():
                kind = str(spec.annotation)
                if param not in TEXT_PARAMS or (name, param) in PARSED:
                    continue
                if "str" in kind and "List" not in kind and "Dict" not in kind:
                    yield pytest.param(cls, param, id="%s.%s" % (name, param))


CASES = list(_cases())


def test_the_sweep_found_the_components():
    assert len(CASES) > 80


@pytest.mark.parametrize("cls,param", CASES)
def test_a_number_and_a_lazy_string_render_like_their_text(cls, param):
    try:
        as_text = str(cls(**{param: "7"}).render())
    except TypeError:
        pytest.skip("needs other arguments")
    if "id=" not in as_text:
        assert str(cls(**{param: 7}).render()) == as_text
    else:  # some components number their ids
        assert "7" in str(cls(**{param: 7}).render())
    str(cls(**{param: gettext_lazy("7")}).render())


def test_the_text_is_still_escaped():
    from djust.components.components.stat_card import StatCard

    class Odd:
        def __str__(self):
            return "<b>"

    html = str(StatCard(label="x", value=Odd()).render())
    assert "<b>" not in html and "&lt;b&gt;" in html
