"""A theme set on a connection wins over the cookies that connection arrived with."""

from __future__ import annotations

from types import SimpleNamespace

from djust.theming.manager import ThemeManager


def manager(**cookies):
    return ThemeManager(request=SimpleNamespace(COOKIES=cookies, session={}))


def test_the_cookie_counts_until_something_is_set():
    themes = manager(djust_theme_preset="blue")
    assert themes.get_state().preset == "blue"
    for preset in ("green", "rose"):
        assert themes.set_preset(preset)
        assert themes.get_state().preset == preset


def test_an_unknown_preset_changes_nothing():
    themes = manager(djust_theme_preset="blue")
    assert not themes.set_preset("nope")
    assert themes.get_state().preset == "blue"


def test_a_pack_can_be_cleared_and_everything_reset():
    themes = manager(djust_theme_pack="nyc_core", djust_theme_preset="blue")
    themes.set_pack(None)
    assert themes.get_state().pack is None
    themes.reset()
    assert themes.get_state() == manager().get_state()
