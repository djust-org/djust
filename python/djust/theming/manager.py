"""
Theme state management for djust.

Manages theme preset and mode preferences, with session persistence.
"""

import re
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from django.conf import settings
from django.http import HttpRequest

from .._log_utils import sanitize_for_log
from ._types import ThemePreset

# Theme config reader lives in the leaf ._config module so registry.py and
# css_generator.py can read it without importing manager (the edge that closed
# the presets↔registry↔manager and manager↔theme_css_generator↔css_generator
# cyclic-import SCCs — CodeQL #2351/#2357-#2362).
from ._config import get_theme_config, parse_preset_names


_log = logging.getLogger(__name__)

# ``selectable_presets`` values already warned about, so a bad setting logs once
# per process rather than once per request.
_WARNED_SELECTABLE: set[str] = set()


def _configured_preset_names(raw: object, registered: Any) -> list[str] | None:
    """The names ``DJUST_CONFIG["theme"]["selectable_presets"]`` limits the
    picker to, or ``None`` for no limit.

    A bad setting must not take the site down: it is read on every request by
    the context processor, and a preset can disappear in a later release. So an
    unusable value logs one warning (``djust_theming.W003`` reports it at
    ``manage.py check``) and unknown names are dropped; when nothing usable is
    left every preset is listed.
    """
    try:
        names = parse_preset_names(raw)
    except ValueError as exc:
        _warn_selectable_once(repr(raw), "ignoring it: %s", sanitize_for_log(str(exc)))
        return None
    if not names:
        return None
    unknown = [name for name in names if name not in registered]
    if unknown:
        _warn_selectable_once(
            repr(raw),
            "ignoring unknown preset name(s) %s",
            sanitize_for_log(", ".join(map(repr, unknown))),
        )
        names = [name for name in names if name in registered]
    return names or None


def _warn_selectable_once(key: str, message: str, *args: object) -> None:
    if key in _WARNED_SELECTABLE:
        return
    _WARNED_SELECTABLE.add(key)
    _log.warning("DJUST_CONFIG['theme']['selectable_presets'] is invalid; " + message, *args)


# NOTE: ``get_preset`` is imported lazily inside ``ThemeManager.get_preset``
# (the only call site) to avoid the
# ``presets → registry → manager → presets`` cyclic-import SCC that
# CodeQL flagged in alert #2352.

ThemeMode = Literal["light", "dark", "system"]

# Layout names are template names ("sidebar", "sidebar-topbar", ...).
_LAYOUT_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Languages that use right-to-left script direction.
RTL_LANGUAGES = frozenset(
    {
        "ar",  # Arabic
        "he",  # Hebrew
        "fa",  # Farsi / Persian
        "ur",  # Urdu
        "ps",  # Pashto
        "sd",  # Sindhi
        "ckb",  # Central Kurdish (Sorani)
        "yi",  # Yiddish
        "dv",  # Divehi / Maldivian
        "ku",  # Kurdish
        "ug",  # Uyghur
    }
)


@dataclass
class ThemeState:
    """Current theme state."""

    theme: str  # Design system theme (material, ios, fluent, etc.)
    preset: str  # Color preset
    mode: ThemeMode
    resolved_mode: str  # 'light' or 'dark' (system resolved to actual)
    pack: str | None = None  # Theme pack name (optional, overrides theme + preset)
    layout: str = ""  # Layout template (sidebar, topbar, dashboard, centered, etc.)

    def to_dict(self) -> dict:
        """Convert to dictionary for serialization."""
        return {
            "theme": self.theme,
            "preset": self.preset,
            "mode": self.mode,
            "resolved_mode": self.resolved_mode,
            "pack": self.pack,
        }


def get_css_prefix() -> str:
    """Get the configured CSS namespace prefix."""
    return str(get_theme_config().get("css_prefix", ""))


def get_direction() -> str:
    """Resolve the text direction for the current configuration.

    Returns ``"ltr"`` or ``"rtl"``.  When the config value is ``"auto"``
    (the default), the direction is inferred from Django's
    ``settings.LANGUAGE_CODE`` by checking the primary language subtag
    against :data:`RTL_LANGUAGES`.
    """
    config = get_theme_config()
    direction = config.get("direction", "auto")

    if direction in ("ltr", "rtl"):
        return str(direction)

    # "auto" -- detect from LANGUAGE_CODE
    lang_code = getattr(settings, "LANGUAGE_CODE", "en")
    # Extract primary language subtag (e.g. "ar-sa" -> "ar")
    primary = lang_code.split("-")[0].lower()
    return "rtl" if primary in RTL_LANGUAGES else "ltr"


def generate_css_for_state(state: "ThemeState", css_prefix: str = "") -> str:
    """
    Generate CSS for a given theme state, handling pack-vs-theme selection.

    Central function that consolidates the pack-or-theme CSS generation logic
    previously duplicated across theme_tags, views, context_processors, and mixins.

    Args:
        state: Current ThemeState (from ThemeManager.get_state())
        css_prefix: Namespace prefix for component CSS classes (e.g. "dj-")

    Returns:
        Generated CSS string
    """
    if state.pack:
        try:
            from .pack_css_generator import generate_pack_css

            return generate_pack_css(pack_name=state.pack)
        except ValueError:
            # Fall back to theme generator if pack not found
            pass

    from .theme_css_generator import generate_theme_css

    return generate_theme_css(
        theme_name=state.theme,
        color_preset=state.preset,
        css_prefix=css_prefix,
    )


def generate_critical_css_for_state(state: "ThemeState", css_prefix: str = "") -> str:
    """
    Generate critical CSS for a given theme state (for inline delivery).

    Critical CSS contains only tokens, custom properties, and layer declarations
    needed for first paint. This is the complement of
    ``generate_deferred_css_for_state()``.

    Args:
        state: Current ThemeState (from ThemeManager.get_state())
        css_prefix: Namespace prefix for component CSS classes (e.g. "dj-")

    Returns:
        Critical CSS string suitable for inlining in a <style> tag.
    """
    if state.pack:
        try:
            from .pack_css_generator import ThemePackCSSGenerator

            pack_gen = ThemePackCSSGenerator(pack_name=state.pack)
            critical = pack_gen.theme_generator.generate_critical_css()
            # Include design system tokens (form, layout, typography vars)
            # in critical CSS so they're available for first paint.
            ds_vars = pack_gen._generate_design_system_vars()
            # Framework CSS (theme vars → Bootstrap/Tailwind selectors) is
            # emitted separately by {% theme_framework_overrides %} so it
            # loads AFTER the framework's static CSS file in the cascade.
            return critical + "\n" + ds_vars
        except ValueError:
            pass

    from .theme_css_generator import CompleteThemeCSSGenerator

    gen = CompleteThemeCSSGenerator(state.theme, state.preset, css_prefix=css_prefix)
    return gen.generate_critical_css()


def generate_deferred_css_for_state(state: "ThemeState", css_prefix: str = "") -> str:
    """
    Generate deferred CSS for a given theme state (for async loading).

    Deferred CSS contains base styles, utilities, typography classes, and
    component styles. This is the complement of
    ``generate_critical_css_for_state()``.

    Args:
        state: Current ThemeState (from ThemeManager.get_state())
        css_prefix: Namespace prefix for component CSS classes (e.g. "dj-")

    Returns:
        Deferred CSS string suitable for serving from a <link> tag.
    """
    if state.pack:
        try:
            from .pack_css_generator import ThemePackCSSGenerator

            pack_gen = ThemePackCSSGenerator(pack_name=state.pack)
            return (
                pack_gen.theme_generator.generate_deferred_css()
                + "\n"
                + pack_gen.generate_pack_additions()
            )
        except ValueError:
            pass

    from .theme_css_generator import CompleteThemeCSSGenerator

    gen = CompleteThemeCSSGenerator(state.theme, state.preset, css_prefix=css_prefix)
    return gen.generate_deferred_css()


def get_theme_manager(request: HttpRequest | None = None) -> "ThemeManager":
    """
    Get or create a cached ThemeManager for the given request.

    Caches the instance on ``request._djust_theme_manager`` so that
    multiple template tags / context processors within the same
    request reuse a single ThemeManager (same pattern Django uses
    for ``request.user``).

    A falsy ``request`` is treated as no request. A tag rendered by the Rust
    engine or by the ADR-030 bridge probe reads ``context.get("request")``,
    which is ``""`` when the template context has none; ``""`` is not
    something a manager can be cached on.
    """
    if request:
        manager: ThemeManager | None = getattr(request, "_djust_theme_manager", None)
        if manager is not None:
            return manager
        manager = ThemeManager(request=request)
        request._djust_theme_manager = manager
        return manager
    # No request — cannot cache, return fresh instance
    return ThemeManager(request=None)


class ThemeManager:
    """
    Manages theme state for a session.

    Handles preset selection, mode switching, and session persistence.
    """

    VALID_MODES = ("light", "dark", "system")

    def __init__(self, request: HttpRequest | None = None):
        """
        Initialize theme manager.

        Args:
            request: Django HTTP request (for session access)
        """
        self.request = request
        self.config = get_theme_config()
        self._session_key = self.config["session_key"]
        # What was set on this manager, by state key. It wins over the theme
        # cookies, which are those the request arrived with: a live
        # connection's request keeps them for its whole life.
        self._set_here: dict[str, Any] = {}
        self._ignore_cookies = False

    @property
    def session(self) -> Any:
        """Get session if available."""
        if self.request is not None and hasattr(self.request, "session"):
            return self.request.session
        return None

    def _get_session_data(self) -> dict:
        """Get theme data from session."""
        session = self.session
        if session is None:
            return {}
        data: dict = session.get(self._session_key, {})
        return data

    def _set_session_data(self, data: dict) -> None:
        """Save theme data to session."""
        session = self.session
        if session is not None and self.config["persist_in_session"]:
            session[self._session_key] = data

    def reset(self) -> None:
        """Clear persisted theme state, returning to configured defaults.

        Removes the session entry rather than writing defaults into it, so a
        later change to the project's configured defaults still takes effect
        for this user.
        """
        self._set_here = {}
        self._ignore_cookies = True
        session = self.session
        if session is not None:
            session.pop(self._session_key, None)

    def get_state(self) -> ThemeState:
        """
        Get current theme state.

        Returns:
            ThemeState with current theme, preset and mode
        """
        from ._registry_accessor import get_registry

        logger = logging.getLogger(__name__)

        registry = get_registry()
        session_data = self._get_session_data()

        # Check cookies for theme, preset, and pack (set by JavaScript).
        #
        # #1013 — sites WITHOUT a user-facing theme switcher can disable cookie
        # reads via ``DJUST_CONFIG['theme']['enable_client_override']: False``
        # to prevent cross-project cookie bleed on localhost (every djust site
        # answering on localhost shares a cookie jar — `djust_theme_pack` set
        # by project A pins the palette for project B). Default ``True`` for
        # back-compat: sites with a user-facing switcher keep working.
        #
        # #1158 — sites WITH a user-facing switcher (so cookies must stay on)
        # can opt into a per-project cookie namespace via
        # ``DJUST_CONFIG['theme']['cookie_namespace']: '<ns>'``. When set,
        # the four theming cookies become ``<ns>_djust_theme``,
        # ``<ns>_djust_theme_preset``, ``<ns>_djust_theme_pack``,
        # ``<ns>_djust_theme_layout``. With a namespace set, both sides use only
        # the namespaced name: an unprefixed cookie is another project's and
        # is ignored (#4207).
        theme = None
        preset = None
        pack = None
        layout = ""
        enable_client_override = bool(self.config.get("enable_client_override", True))
        if self.request and enable_client_override and not self._ignore_cookies:
            cookies = self.request.COOKIES
            ns = (self.config.get("cookie_namespace") or "").strip()
            prefix = f"{ns}_" if ns else ""

            # With a namespace, read only the namespaced cookie: an unprefixed
            # ``djust_theme*`` cookie belongs to another project on the same
            # host, and honouring it is the cross-project bleed #1158 closed.
            # An empty namespaced value is deliberate (a user cleared a layout)
            # and is returned as "" (#1169(a)).
            def _read(name: str, default: str = "") -> str:
                return str(cookies.get(f"{prefix}{name}", default))

            # _read returns "" when the cookie is set to empty; preserve that
            # rather than coercing to None via `or None` (which would re-trigger
            # the bleed-through path the namespaced read just closed).
            raw_theme = _read("djust_theme")
            raw_preset = _read("djust_theme_preset")
            raw_pack = _read("djust_theme_pack")
            theme = raw_theme if raw_theme else None
            preset = raw_preset if raw_preset else None
            pack = raw_pack if raw_pack else None
            layout = _read("djust_theme_layout", "")
            logger.debug(
                "Cookies (ns=%r): theme=%s, preset=%s, pack=%s, layout=%s",
                ns,
                sanitize_for_log(theme),
                sanitize_for_log(preset),
                sanitize_for_log(pack),
                sanitize_for_log(layout),
            )
        elif self.request:
            logger.debug("Cookies skipped — DJUST_CONFIG.theme.enable_client_override=False")

        theme = self._set_here.get("theme", theme)
        preset = self._set_here.get("preset", preset)
        pack = self._set_here.get("pack", pack)

        # Fall back to session, then config default
        if not theme:
            theme = session_data.get("theme", self.config["theme"])
        if not preset:
            preset = session_data.get("preset", self.config["preset"])
        if not pack:
            pack = session_data.get("pack", self.config.get("pack"))

        mode = session_data.get("mode", self.config["default_mode"])

        logger.debug(
            "Resolved before validation: theme=%s, preset=%s, pack=%s, mode=%s",
            sanitize_for_log(theme),
            sanitize_for_log(preset),
            sanitize_for_log(pack),
            mode,
        )

        # If pack is set, override theme and preset from pack. A pack name
        # that isn't registered falls back to the session pack, then to the
        # configured default pack, then to no pack.
        if pack:
            from .theme_packs import get_theme_pack

            theme_pack = None
            for candidate in (pack, session_data.get("pack"), self.config.get("pack")):
                if isinstance(candidate, str) and candidate:
                    theme_pack = get_theme_pack(candidate)
                    if theme_pack is not None:
                        pack = candidate
                        break
            if theme_pack is None:
                pack = None
            else:
                theme = theme_pack.design_theme
                preset = theme_pack.color_preset

        # Validate theme
        if not registry.has_theme(theme):
            theme = "material"

        # Validate preset
        if not registry.has_preset(preset):
            preset = "default"

        # Validate mode
        if mode not in self.VALID_MODES:
            mode = "system"

        # Validate layout: a layout is a template name, so only simple
        # identifiers are accepted; anything else resolves to the base layout.
        layout = layout or session_data.get("layout", "")
        if not isinstance(layout, str) or not _LAYOUT_NAME_RE.fullmatch(layout):
            layout = ""

        # Resolve system mode (default to light for server-side)
        resolved_mode = mode if mode != "system" else "light"

        return ThemeState(
            theme=theme,
            preset=preset,
            mode=mode,
            resolved_mode=resolved_mode,
            pack=pack,
            layout=layout,
        )

    def set_theme(self, theme_name: str) -> bool:
        """
        Set design system theme.

        Args:
            theme_name: Name of theme to use (material, ios, fluent, etc.)

        Returns:
            True if theme was valid and set
        """
        from ._registry_accessor import get_registry

        if not get_registry().has_theme(theme_name):
            return False

        session_data = self._get_session_data()
        session_data["theme"] = self._set_here["theme"] = theme_name
        self._set_session_data(session_data)
        return True

    def set_preset(self, preset_name: str) -> bool:
        """
        Set color preset.

        Args:
            preset_name: Name of color preset to use

        Returns:
            True if preset was valid and set
        """
        from ._registry_accessor import get_registry

        if not get_registry().has_preset(preset_name):
            return False

        session_data = self._get_session_data()
        session_data["preset"] = self._set_here["preset"] = preset_name
        self._set_session_data(session_data)
        return True

    def set_pack(self, pack_name: str | None) -> bool:
        """Set the active theme pack.

        The sibling of :meth:`set_theme` and :meth:`set_preset`, and the only
        way to select a pack at runtime — a pack bundles a design system and a
        colour preset, so setting one overrides both (see the pack branch in
        :meth:`get_state`).

        Args:
            pack_name: Name of the pack, or ``None`` to clear the pack and fall
                back to the design system + preset.

        Returns:
            True if the pack was known and stored, or cleared.
        """
        from ._registry_accessor import get_registry

        if pack_name is not None and not get_registry().has_pack(pack_name):
            return False

        session_data = self._get_session_data()
        self._set_here["pack"] = pack_name
        if pack_name is None:
            session_data.pop("pack", None)
        else:
            session_data["pack"] = pack_name
        self._set_session_data(session_data)
        return True

    def set_mode(self, mode: str) -> bool:
        """
        Set theme mode.

        Args:
            mode: 'light', 'dark', or 'system'

        Returns:
            True if mode was valid and set
        """
        if mode not in self.VALID_MODES:
            return False

        if mode == "dark" and not self.config["enable_dark_mode"]:
            return False

        session_data = self._get_session_data()
        session_data["mode"] = mode
        self._set_session_data(session_data)
        return True

    def toggle_mode(self) -> str:
        """
        Toggle between light and dark mode.

        If currently in system mode, switches to opposite of system preference.

        Returns:
            New mode ('light' or 'dark')
        """
        state = self.get_state()

        # Toggle based on resolved mode
        new_mode = "light" if state.resolved_mode == "dark" else "dark"
        if not self.set_mode(new_mode):
            # ``enable_dark_mode`` is off: there is no dark mode to switch to.
            new_mode = "light"
            self.set_mode(new_mode)
        return new_mode

    def get_preset(self) -> ThemePreset:
        """Get current theme preset object."""
        from .presets import get_preset

        state = self.get_state()
        return get_preset(state.preset)

    def get_available_presets(self, presets: "str | Iterable[str] | None" = None) -> list[dict]:
        """Get list of available preset metadata.

        Args:
            presets: Limit the list to these preset names (a comma-separated
                string or an iterable), in the order given. ``None`` falls back
                to ``DJUST_CONFIG["theme"]["selectable_presets"]``; when that
                is unset too, every registered preset is listed. An explicit
                argument wins over the setting, and an empty one means "no
                limit". A name that is not a registered preset raises: a typo
                that silently drops a preset from the picker is harder to
                notice than an error.

        Raises:
            ValueError: ``presets`` is not a string or list of names, or names
                an unregistered preset. The SETTING never raises: see
                :func:`_configured_preset_names`.
        """
        from ._registry_accessor import get_registry

        registered = get_registry().list_presets()
        if presets is not None:
            names = parse_preset_names(presets) or None
            unknown = [name for name in names or () if name not in registered]
            if unknown:
                raise ValueError(
                    f"presets names unknown preset(s) {', '.join(map(repr, unknown))}. "
                    f"Run `python manage.py djust_theme list-presets` for the registered names."
                )
        else:
            names = _configured_preset_names(self.config.get("selectable_presets"), registered)
        selected = list(registered.values()) if names is None else [registered[n] for n in names]

        active = self.get_state().preset
        return [
            {
                "name": preset.name,
                "display_name": preset.display_name,
                "description": preset.description,
                "is_active": preset.name == active,
                "primary_hsl": preset.dark.primary.to_hsl(),
                "primary_hsl_light": preset.light.primary.to_hsl(),
            }
            for preset in selected
        ]

    def get_context(self) -> dict:
        """
        Get template context for theme rendering.

        Returns:
            Dict with theme state and presets for templates
        """
        state = self.get_state()
        return {
            "theme_preset": state.preset,
            "theme_mode": state.mode,
            "theme_resolved_mode": state.resolved_mode,
            "theme_presets": self.get_available_presets(),
            "dark_mode_enabled": self.config["enable_dark_mode"],
        }


def __getattr__(name: str) -> Any:  # PEP 562
    """Name the replacement for a re-export djust 2.0 removed (#4207)."""
    from .._removed_settings import refuse_removed_name

    refuse_removed_name(__name__, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
