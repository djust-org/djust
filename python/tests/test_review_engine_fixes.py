"""Template-engine bugs found in the December 2026 code review.

The rendering ones compare with Django's own engine; the update ones drive
``RustLiveView`` the way a socket does (state in, patches out).
"""

import datetime
import json

import pytest
from django.template import Context, Engine, TemplateSyntaxError
from django.utils import timezone, translation

from djust._rust import RustLiveView, render_template


def django(source, context=None):
    return Engine().from_string(source).render(Context(context or {}))


def assert_like_django(source, context=None):
    expected = django(source, dict(context or {}))
    assert render_template(source, dict(context or {})) == expected
    return expected


def live(source, **state):
    view = RustLiveView(source)
    view.update_state(state)
    view.render_with_diff()
    return view


def event(view, **state):
    """One event: its new values, and the page after it."""
    view.update_state(state)
    view.set_changed_keys(list(state))
    html, patches, _version = view.render_with_diff()
    return html, json.loads(patches or "[]")


# -- conditions -------------------------------------------------------------


@pytest.mark.parametrize(
    "condition",
    [
        'p == "salt and pepper"',
        'p != "salt and pepper"',
        'q == "this or that"',
        '"salt and pepper" in l',
        '"nope and nope" not in l',
        'e == "a == b"',
        'e != "a == b"',
        'q|default:"a or b" == "this or that"',
        'none|default:"a or b" == "a or b"',
        'e == "a \\" or b" or one',
        "one < two and two < three",
        "one == one == t",
        "one < two < three",
        "three > two > one",
        "one in nums == t",
        "one == two in bools",
        "not one in nums",
        "not one == two",
        "one is not none",
        "none is none and one",
        "one >= one",
        "two <= one or t",
        'p == "x" or q == "this or that" and t',
    ],
)
def test_if_conditions_match_django(condition):
    context = {
        "p": "salt and pepper",
        "q": "this or that",
        "e": "a == b",
        "l": ["salt and pepper"],
        "one": 1,
        "two": 2,
        "three": 3,
        "nums": [1, 2],
        "bools": [False],
        "t": True,
        "none": None,
    }
    assert_like_django("{% if " + condition + " %}yes{% else %}no{% endif %}", context)


# -- values -----------------------------------------------------------------


def test_neighbouring_large_ids_are_separate_dict_entries():
    first = 1234567890123456789
    source = (
        "{% for k, v in d.items %}{{ k }}={{ v }};{% endfor %}{{ d|length }}"
        "{% if other in d %}in{% endif %}"
    )
    context = {"d": {first + i: i for i in range(3)}, "other": first + 9}
    assert assert_like_django(source, context).endswith("=2;3")


@pytest.mark.parametrize("spec", [".70000f", ".70000e", "#.70000g"])
def test_stringformat_takes_any_precision(spec):
    assert_like_django("{{ f|stringformat:'" + spec + "' }}", {"f": 1.5})


@pytest.mark.parametrize(
    "source",
    [
        r'{% with a="q \"z z\" w" %}{{ a }}{% endwith %}',
        r'{% for x in l %}{% cycle "a \"b c\"" "d" %}{% endfor %}',
    ],
)
def test_an_escaped_quote_does_not_end_a_tag_literal(source):
    assert_like_django(source, {"l": [1, 2]})


def test_a_comment_ends_at_the_first_endcomment():
    assert_like_django("a{% comment %} use {% comment %} here {% endcomment %}b<p>rest</p>")


def test_an_unclosed_comment_is_an_error():
    source = "a\n{% comment %}b</div>"
    with pytest.raises(TemplateSyntaxError):
        django(source)
    with pytest.raises(Exception, match="Unclosed tag on line 2: 'comment'"):
        render_template(source, {})


@pytest.mark.parametrize("language", ["en", "de", "fr", "ar"])
def test_dates_durations_and_yesno_follow_the_language(language):
    now = timezone.now()
    context = {
        "past": now - datetime.timedelta(days=400, hours=3),
        "recent": now - datetime.timedelta(hours=3, minutes=2, seconds=30),
        "future": now + datetime.timedelta(days=3, hours=2, minutes=30),
        "day": datetime.datetime(2026, 12, 23, 15, 4),
        "yes": True,
        "none": None,
    }
    source = (
        "{{ past|timesince }}|{{ recent|timesince }}|{{ future|timeuntil }}|{{ now|timesince }}|"
        "{{ yes|yesno }}|{{ none|yesno }}|{{ day|date }}|{{ day|time }}"
    )
    with translation.override(language):
        expected = assert_like_django(source, context)
        # A live view puts the raw settings in the context (#713).
        settings_copy = {"DATE_FORMAT": "N j, Y", "TIME_FORMAT": "P"}
        assert render_template(source, {**context, **settings_copy}) == expected


# -- updates ----------------------------------------------------------------


def test_a_failed_render_does_not_lose_the_events_values():
    view = live(
        '<div dj-root><p>{{ x }}</p><i>{{ y }}</i>{% if bad %}{% include "gone.html" %}{% endif %}</div>',
        x=1,
        y=1,
        bad=False,
    )
    event(view, y=2)
    with pytest.raises(Exception, match="gone.html"):
        event(view, x=2, bad=True)
    html, patches = event(view, bad=False, y=3)
    assert ">2</p>" in html and ">3</i>" in html
    assert {p["text"] for p in patches if p["type"] == "SetText"} == {"2", "3"}


@pytest.mark.parametrize(
    "inside",
    ["<p>{{ n }}</p>", '<textarea name="t">{{ n }}</textarea>', "<p>a {{ n }} b</p>"],
)
def test_text_inside_an_ignored_element_is_left_alone(inside):
    view = live(
        '<div dj-root><div dj-update="ignore">' + inside + "</div><b>{{ m }}</b></div>", n=1, m=1
    )
    assert event(view, n=2)[1] == []
    assert event(view, n=3)[1] == []
    _html, patches = event(view, n=4, m=2)
    assert [(p["type"], p.get("text")) for p in patches] == [("SetText", "2")]


@pytest.mark.parametrize(
    ("source", "states"),
    [
        ('{% if "x"|add:b == "xc" %}yes{% else %}no{% endif %}', [{"b": "b"}, {"b": "c"}]),
        ('{% firstof ""|default:b|default:"z" %}', [{"b": "b"}, {"b": "c"}]),
        ('{% cycle "x"|add:b|add:"y" "z" %}', [{"b": "b"}, {"b": "c"}]),
    ],
)
def test_a_name_used_only_as_a_filter_argument_updates(source, states):
    source = "<div dj-root><p>" + source + "</p></div>"
    view = live(source, **states[0])
    html, _patches = event(view, **states[1])
    assert django(source, states[1]).split("<p>")[1].split("</p>")[0] in html


def test_resetcycle_is_applied_in_a_partial_render():
    source = (
        "<div dj-root><p>{% cycle 'a' 'b' as q %}{% for x in l %}{% cycle q %}{% endfor %}"
        "{% resetcycle q %}{% cycle q %}</p>{{ n }}</div>"
    )
    view = live(source, l=[1, 2], n=1)
    html, _patches = event(view, n=2)
    assert ">" + django(source, {"l": [1, 2], "n": 2}).split("<p>")[1].split("</p>")[0] in html


def test_a_loop_is_not_served_from_another_language_or_zone():
    row = "{% for d in l %}<i>{{ d|date:'F H:i' }}</i>{% endfor %}"
    source = "<div dj-root>{% load tz %}{% timezone tz %}<p>" + row + "</p>{% endtimezone %}</div>"
    moment = datetime.datetime(2026, 5, 1, 12, 0, tzinfo=datetime.timezone.utc)
    view = RustLiveView(source)
    view.set_loop_render_cache_enabled(True)
    assert "May 12:00" in event(view, l=[moment], tz="UTC")[0]
    assert "May 21:00" in event(view, l=[moment], tz="Asia/Tokyo")[0]
    with translation.override("de"):
        assert "Mai 21:00" in event(view, l=[moment], tz="Asia/Tokyo")[0]


def test_a_loop_is_not_served_unescaped_to_an_escaping_include(tmp_path):
    (tmp_path / "rows.html").write_text("{% for x in l %}<p>{{ x }}</p>{% endfor %}")
    view = RustLiveView(
        '<div dj-root>{% autoescape off %}{% include "rows.html" %}{% endautoescape %}'
        '{% include "rows.html" %}</div>',
        [str(tmp_path)],
    )
    view.set_loop_render_cache_enabled(True)
    html, _patches = event(view, l=["<b>1</b>"])
    assert "<b" in html and "&lt;b&gt;1&lt;/b&gt;" in html


@pytest.mark.parametrize(
    "leaf, expected",
    [
        ("[{{ block.super }}]", "[H1]"),
        ("[{{ block.super|lower }}]", "[h1]"),
        ("[{{ block.super|safe }}]", "[H1]"),
        ("[{{ block.super|safe|lower }}]", "[h1]"),
        ("{% if a %}{{ block.super }}{% endif %}!", "H1!"),
    ],
)
def test_block_super_in_a_flattened_page_is_the_parent_body(tmp_path, leaf, expected):
    from djust._rust import resolve_template_inheritance

    (tmp_path / "base.html").write_text("<p>{% block head %}H{{ a }}{% endblock %}</p>")
    (tmp_path / "mid.html").write_text(
        '{% extends "base.html" %}{% block head %}{{ block.super }}'
        "{% block tail %}{% endblock %}{% endblock %}"
    )
    (tmp_path / "leaf.html").write_text(
        '{% extends "mid.html" %}{% block head %}' + leaf + "{% endblock %}"
    )
    source = resolve_template_inheritance("leaf.html", [str(tmp_path)])
    html = RustLiveView("<div dj-root>" + source + "</div>")
    html.update_state({"a": 1})
    assert expected in html.render()


@pytest.mark.parametrize("chain", ["add:x", "default:x", "lower|add:x", "cut:'z'|add:x"])
@pytest.mark.parametrize("parent", ["H", "{% if no %}H{% endif %}"])
def test_a_filter_that_block_super_needs_escaped_is_not_flattened(tmp_path, chain, parent):
    from djust._rust import resolve_template_inheritance

    (tmp_path / "base.html").write_text("<p>{% block head %}" + parent + "{% endblock %}</p>")
    (tmp_path / "leaf.html").write_text(
        '{% extends "base.html" %}{% block head %}[{{ block.super|' + chain + " }}]{% endblock %}"
    )
    # ``{% filter %}`` prints its result as it is, so such a chain is not written as one.
    source = resolve_template_inheritance("leaf.html", [str(tmp_path)])
    assert "{% filter" not in source
    assert "{{ block.super |" in source


def test_a_loop_cache_does_not_outlive_its_template():
    """The cache names a loop by its address. A full template cache freed the
    template, and another loop at the same address got the first one's rows."""
    from djust._rust import render_template

    bodies = ["<p>{{ x }}</p>", "<p>{{ x|safe }}</p>"]
    source = "".join(
        "<ul>{%% for x in a%d %%}%s{%% endfor %%}</ul>" % (i, bodies[i % 2]) for i in range(12)
    )
    state = {"a%d" % i: ["<b>1</b>"] for i in range(12)}
    view = RustLiveView("<div dj-root>" + source + "</div>")
    view.set_loop_render_cache_enabled(True)
    view.update_state(state)
    view.render_with_diff()
    assert view.loop_render_cache_misses() == 12
    view.update_state(state)
    view.set_changed_keys(list(state))
    view.render_with_diff()
    assert view.loop_render_cache_hits() == 12
    # More sources than the template cache keeps: the view's own is dropped.
    for i in range(2100):
        render_template("{{ y }}%d" % i, {})
    view.update_state(state)
    view.set_changed_keys(list(state))
    html = view.render_with_diff()[0]
    assert html.count("&lt;b&gt;") == 6
    # The new parse starts over instead of trusting the old addresses.
    assert view.loop_render_cache_misses() == 12


def test_whitespace_in_an_attribute_value_is_kept():
    from djust._rust import strip_html_comments_and_whitespace

    html = '<input   value="a  b\nc"  class="x\n   y">'
    assert strip_html_comments_and_whitespace(html) == '<input value="a  b\nc" class="x y">'


def test_a_queryset_leaf_keeps_a_safe_string_and_a_wide_integer():
    from django.utils.safestring import SafeString, mark_safe

    from djust._rust import serialize_queryset

    class Row:
        safe = mark_safe("<b>x</b>")
        big = 2**63 + 1

    row = serialize_queryset([Row()], ["safe", "big"], keep_types=True)[0]
    assert row["safe"] == "<b>x</b>" and row["big"] == 2**63 + 1
    assert isinstance(row["safe"], SafeString)
