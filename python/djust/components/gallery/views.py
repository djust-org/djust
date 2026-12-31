"""Django views for the component gallery.

Provides three views:
- ``gallery_index_view`` — landing page with category cards
- ``gallery_category_view`` — per-category page with rendered components
- ``gallery_view`` — legacy monolithic page with all components
"""

import logging
from typing import Any, Dict, List, Literal, Optional, Tuple, cast

from django.http import HttpRequest, HttpResponse, Http404
from django.template.backends.base import BaseEngine
from django.templatetags.static import static
from django.utils.html import escape

from djust._internal.render.include_guard import include_guard_scope
from djust._log_utils import sanitize_for_log

from .access import gallery_access
from .registry import get_gallery_data

logger = logging.getLogger(__name__)


# ── Theme helpers ──


def _get_theme_css(
    preset: str = "default",
    design_system: str = "material",
    mode: Literal["light", "dark", "system"] = "light",
) -> str:
    """Generate theme CSS from the theming package, or return "" if unavailable.

    The import path here was ``djust_theming``, which is not a Python package —
    ``djust_theming`` is only the *static* namespace (``static/djust_theming/``).
    The real package is ``djust.theming``. Every call therefore raised
    ModuleNotFoundError, which the bare ``except`` below swallowed, so the
    gallery rendered with **no theme CSS at all**: no design tokens, and
    consequently every component in it unstyled.
    """
    try:
        from djust.theming.manager import ThemeState, generate_css_for_state

        state = ThemeState(
            theme=design_system,
            preset=preset,
            mode=mode,
            resolved_mode=mode,
        )
        css: str = generate_css_for_state(state)
        return css
    except Exception:
        # Keep the gallery renderable, but do not do it silently — a silent
        # fallback here is indistinguishable from "this theme has no CSS".
        #
        # sanitize_for_log on all three: they come from the gallery's own
        # cookies, so they are request data (CodeQL py/log-injection).
        logger.exception(
            "component gallery could not generate theme CSS for %s/%s/%s",
            sanitize_for_log(design_system),
            sanitize_for_log(preset),
            sanitize_for_log(mode),
        )
        return ""


def _get_theme_options() -> Tuple[List[str], List[str]]:
    """Get available presets and design systems from the theming package."""
    try:
        from djust.theming.presets import THEME_PRESETS
        from djust.theming.theme_packs import DESIGN_SYSTEMS

        presets = sorted(THEME_PRESETS.keys())
        systems = sorted(DESIGN_SYSTEMS.keys())
        return presets, systems
    except Exception:
        logger.exception("component gallery could not enumerate theme options")
        return ["default"], ["material"]


def _project_theme_defaults(request: HttpRequest) -> Tuple[str, str, str]:
    """The project's configured (preset, design system, mode).

    The gallery used to hardcode these to ``default`` / ``material`` / ``light``,
    so a project that configured a preset or ``default_mode: "dark"`` still got
    a light, default-palette component gallery — the one place a developer goes
    to see what their own theme actually looks like.

    These are defaults only: an in-gallery selection (a cookie) still wins.
    """
    try:
        from djust.theming.manager import get_theme_manager

        state = get_theme_manager(request).get_state()
        return state.preset, state.theme, state.resolved_mode
    except Exception:
        # Keep the gallery renderable, but not silently — the fallback is
        # indistinguishable from "this project has no theme configured".
        logger.exception("component gallery could not resolve the project theme")
        return "default", "material", "light"


def _resolve_theme(request: HttpRequest) -> Tuple[str, str, str, str]:
    """Read theme cookies, validate against allowlists, generate CSS.

    Returns (mode, theme_css, ds_options, preset_options).
    """
    presets, systems = _get_theme_options()
    default_preset, default_ds, default_mode = _project_theme_defaults(request)

    # A cookie is an explicit choice made in the gallery's own toolbar; with no
    # cookie, fall back to what the project configured rather than a hardcoded
    # default.
    _ds_raw = request.COOKIES.get("gallery_ds", default_ds)
    design_system = _ds_raw if _ds_raw in systems else default_ds
    if design_system not in systems:
        design_system = "material"

    _preset_raw = request.COOKIES.get("gallery_preset", default_preset)
    preset = _preset_raw if _preset_raw in presets else default_preset
    if preset not in presets:
        preset = "default"

    _mode_raw = request.COOKIES.get("gallery_mode", default_mode)
    # Narrowed to the Literal ThemeState accepts: the cookie is untyped, and
    # the membership test is what actually constrains it.
    mode: Literal["light", "dark"] = (
        cast(Literal["light", "dark"], _mode_raw) if _mode_raw in ("light", "dark") else "light"
    )

    theme_css = _get_theme_css(preset=preset, design_system=design_system, mode=mode)

    # Defense-in-depth: `design_system` and `preset` are already constrained to the
    # allowlists above, so they cannot contain HTML-special characters. We still
    # escape() here so static analyzers (CodeQL py/reflective-xss) can see that
    # cookie-derived data never reaches HTML output without sanitization.
    ds_options = "".join(
        f'<option value="{escape(s)}"{" selected" if s == design_system else ""}>'
        f"{escape(s.replace('_', ' ').title())}</option>"
        for s in systems
    )
    preset_options = "".join(
        f'<option value="{escape(p)}"{" selected" if p == preset else ""}>'
        f"{escape(p.replace('_', ' ').title())}</option>"
        for p in presets
    )

    return mode, theme_css, ds_options, preset_options


# ── Shared rendering functions ──


def _render_head(mode: str, theme_css: str, title: str = "djust-components Gallery") -> str:
    """Return the <head> block with theme CSS, component CSS, and gallery styles."""
    theming_base_link = ""
    try:
        theming_base_link = (
            f'<link rel="stylesheet" href="{static("djust_theming/css/scaffold.css")}">'
        )
    except Exception as exc:
        # djust_theming may not be installed / staticfiles may not resolve it; skip silently.
        logger.debug("Optional djust_theming base CSS link unavailable: %s", exc)

    # Versioned, like every other asset link: Django's static server sends no
    # `Cache-Control`, so a bare link is cached heuristically and an edit to the
    # stylesheet stays invisible on the page it was made for.
    try:
        from djust.theming.templatetags.theme_tags import _theme_asset_version

        asset_version = f"?v={_theme_asset_version()}"
    except Exception as exc:
        logger.debug("Theming asset version unavailable, linking styles unversioned: %s", exc)
        asset_version = ""

    return f"""\
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    {theming_base_link}
    <style data-djust-theme>{theme_css}</style>
    <link rel="stylesheet" href="{static("djust_components/components.css")}{asset_version}">
    <link rel="stylesheet" href="{static("djust_components/components-classes.css")}{asset_version}">
    <style>
        /* ── Token aliases ──
           The layout rules below reference `--color-bg`, `--color-text`,
           `--color-border`, `--color-text-secondary`, `--color-bg-subtle` and
           `--color-primary`. NONE of those names exist in the theming system,
           which emits the semantic set (`--background`, `--foreground`,
           `--border`, `--muted`, `--primary`) plus `--color-brand-*`.

           So the gallery's own chrome has never actually been themed: every
           `var(--color-*)` was undefined and the declarations were dropped,
           which happens to look correct in light mode (browser default is
           dark-on-light) and is unreadable in dark mode — the header and
           section headings rendered white on white.

           Aliased rather than renamed so the mapping is one place, and so a
           theme pack can override any of them individually. */
        :root {{
            --color-bg: hsl(var(--background, 0 0% 100%));
            --color-text: hsl(var(--foreground, 240 10% 4%));
            --color-text-secondary: hsl(var(--muted-foreground, 240 4% 46%));
            --color-border: hsl(var(--border, 240 6% 90%));
            --color-bg-subtle: hsl(var(--muted, 240 5% 96%));
            --color-primary: hsl(var(--primary, 240 6% 10%));
        }}

        /* ── Reset — scoped to gallery layout only, not component internals ── */
        *, *::before, *::after {{ box-sizing: border-box; }}
        body {{ margin: 0; }}
        h1, h2, h3, p {{ margin: 0; }}
        .gallery-header, .gallery-sidebar, .gallery-content,
        .gallery-body, .category-section, .category-grid,
        .gallery-toolbar, .toolbar-group, .gallery-breadcrumb,
        .category-nav, .variant-section, .variant-label {{ margin: 0; padding: 0; }}

        body {{
            font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif);
            background: var(--color-bg);
            color: var(--color-text);
            line-height: 1.6;
        }}

        /* ── Layout ── */
        .gallery-header {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 16px 24px;
            border-bottom: 1px solid var(--color-border);
            position: sticky;
            top: 0;
            background: var(--color-bg);
            z-index: 100;
        }}

        .gallery-header h1 {{
            font-size: 1.25rem;
            font-weight: 600;
        }}

        .gallery-header h1 span {{
            color: var(--color-text-secondary);
            font-weight: 400;
            font-size: 0.875rem;
            margin-left: 8px;
        }}

        .gallery-header h1 a {{
            color: inherit;
            text-decoration: none;
        }}

        .gallery-toolbar {{
            display: flex;
            align-items: center;
            gap: 8px;
        }}

        .gallery-toolbar button {{
            padding: 6px 12px;
            border: 1px solid var(--color-border);
            background: var(--color-bg-subtle);
            color: var(--color-text);
            border-radius: var(--radius-md, 8px);
            cursor: pointer;
            font-size: 0.8rem;
        }}

        .gallery-toolbar button:hover {{
            border-color: var(--color-primary);
        }}

        .gallery-toolbar button.active {{
            background: var(--color-primary);
            color: hsl(var(--primary-foreground));
            border-color: var(--color-primary);
        }}

        .gallery-body {{
            display: flex;
            min-height: calc(100vh - 57px);
        }}

        /* ── Sidebar ── */
        .gallery-sidebar {{
            width: 220px;
            border-right: 1px solid var(--color-border);
            padding: 16px 0;
            position: sticky;
            top: 57px;
            height: calc(100vh - 57px);
            overflow-y: auto;
            flex-shrink: 0;
        }}

        .gallery-sidebar h3 {{
            font-size: 0.7rem;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: var(--color-text-secondary);
            padding: 8px 16px 4px;
            margin-top: 8px;
        }}

        .gallery-sidebar a {{
            display: block;
            padding: 4px 16px;
            color: var(--color-text);
            text-decoration: none;
            font-size: 0.85rem;
        }}

        .gallery-sidebar a:hover {{
            background: var(--color-bg-subtle);
        }}

        .gallery-sidebar a.active {{
            color: var(--color-primary);
            font-weight: 600;
        }}

        /* ── Content ── */
        .gallery-content {{
            flex: 1;
            padding: 24px;
            max-width: 960px;
        }}

        .category-section {{
            margin-bottom: 48px;
        }}

        .category-section h2 {{
            font-size: 1.1rem;
            font-weight: 600;
            margin-bottom: 16px;
            padding-bottom: 8px;
            border-bottom: 1px solid var(--color-border);
        }}

        /* ── Component Card ── */
        .component-card {{
            border: 1px solid var(--color-border);
            border-radius: var(--radius-md, 8px);
            margin-bottom: 24px;
            overflow: hidden;
        }}

        .component-card-header {{
            padding: 12px 16px;
            background: var(--color-bg-subtle);
            border-bottom: 1px solid var(--color-border);
            font-weight: 600;
            font-size: 0.9rem;
            display: flex;
            align-items: center;
            gap: 8px;
        }}

        .component-card-header .tag-badge {{
            font-size: 0.65rem;
            padding: 2px 6px;
            border-radius: var(--radius-sm, 4px);
            background: var(--color-primary);
            color: hsl(var(--primary-foreground));
            font-weight: 500;
        }}

        .variant-section {{
            padding: 16px;
            border-bottom: 1px solid var(--color-border);
        }}

        .variant-section:last-child {{
            border-bottom: none;
        }}

        .variant-label {{
            font-size: 0.75rem;
            color: var(--color-text-secondary);
            margin-bottom: 8px;
            font-weight: 500;
        }}

        .variant-preview {{
            padding: 16px;
            background: var(--color-bg);
            border: 1px solid var(--color-border);
            border-radius: var(--radius-md, 8px);
            overflow: hidden;
            position: relative;
            transform: translateZ(0);
            min-height: 60px;
            max-height: 500px;
            overflow-y: auto;
            z-index: 0;
        }}

        .variant-preview .modal-overlay,
        .variant-preview .sheet-overlay,
        .variant-preview .sheet,
        .variant-preview .palette-overlay,
        .variant-preview .palette-dialog,
        .variant-preview .fab-container,
        .variant-preview .toast-container,
        .variant-preview .dj-connection-status,
        .variant-preview .dj-toast-container,
        .variant-preview .dj-confirm-dialog-backdrop,
        .variant-preview .dj-sidebar,
        .variant-preview .dj-sidebar__backdrop,
        .variant-preview .dj-bottom-sheet__backdrop,
        .variant-preview .dj-cookie-consent--bottom,
        .variant-preview .dj-cookie-consent--top,
        .variant-preview .dj-export-dialog__backdrop,
        .variant-preview .dj-lightbox,
        .variant-preview .dj-tour__overlay,
        .variant-preview .dj-tour__popover,
        .variant-preview .palette {{
            position: absolute !important;
        }}

        .preview-container {{
            transition: max-width 0.3s ease;
        }}

        .preview-container.mobile {{ max-width: 375px; }}
        .preview-container.tablet {{ max-width: 768px; }}
        .preview-container.desktop {{ max-width: none; }}

        .theme-toggle {{
            font-size: 1.1rem;
            background: none;
            border: 1px solid var(--color-border);
            border-radius: var(--radius-md, 8px);
            padding: 6px 10px;
            cursor: pointer;
            color: var(--color-text);
        }}

        .gallery-toolbar select {{
            padding: 6px 8px;
            border: 1px solid var(--color-border);
            background: var(--color-bg-subtle);
            color: var(--color-text);
            border-radius: var(--radius-md, 8px);
            font-size: 0.8rem;
            cursor: pointer;
        }}

        .gallery-toolbar label {{
            font-size: 0.7rem;
            color: var(--color-text-secondary);
            text-transform: uppercase;
            letter-spacing: 0.04em;
        }}

        .toolbar-group {{
            display: flex;
            align-items: center;
            gap: 4px;
        }}

        /* ── Index Page ── */
        .category-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
            gap: 16px;
        }}

        .category-card {{
            border: 1px solid var(--color-border);
            border-radius: var(--radius-md, 8px);
            padding: 20px;
            text-decoration: none;
            color: var(--color-text);
            transition: border-color 0.15s ease, box-shadow 0.15s ease;
        }}

        .category-card:hover {{
            border-color: var(--color-primary);
            box-shadow: 0 2px 8px rgba(0,0,0,0.08);
        }}

        .category-card h3 {{
            font-size: 1rem;
            font-weight: 600;
            margin-bottom: 4px;
        }}

        .category-card .count {{
            font-size: 0.85rem;
            color: var(--color-text-secondary);
        }}

        /* ── Breadcrumb ── */
        .gallery-breadcrumb {{
            font-size: 0.8rem;
            color: var(--color-text-secondary);
            margin-bottom: 16px;
        }}

        .gallery-breadcrumb a {{
            color: var(--color-primary);
            text-decoration: none;
        }}

        /* ── Prev/Next ── */
        .category-nav {{
            display: flex;
            justify-content: space-between;
            margin-top: 32px;
            padding-top: 16px;
            border-top: 1px solid var(--color-border);
        }}

        .category-nav a {{
            color: var(--color-primary);
            text-decoration: none;
            font-size: 0.9rem;
        }}
    </style>
</head>"""


def _render_header(ds_options: str, preset_options: str) -> str:
    """Return the sticky header HTML with theme/preview toolbar."""
    return f"""\
    <header class="gallery-header">
        <h1><a href="./">djust-components</a><span>Gallery</span></h1>
        <div class="gallery-toolbar">
            <div class="toolbar-group">
                <label>Design</label>
                <select id="design-system" onchange="changeTheme()">{ds_options}</select>
            </div>
            <div class="toolbar-group">
                <label>Preset</label>
                <select id="preset" onchange="changeTheme()">{preset_options}</select>
            </div>
            <button onclick="setPreview('mobile', event)">Mobile</button>
            <button onclick="setPreview('tablet', event)">Tablet</button>
            <button class="active" onclick="setPreview('desktop', event)">Desktop</button>
            <button class="theme-toggle" id="theme-toggle" onclick="toggleTheme()" title="Toggle dark mode">&#127769;</button>
        </div>
    </header>"""


def _render_scripts() -> str:
    """Return the JS block for theme toggle, responsive preview, and dj-click shim."""
    return """\
    <script>
        function setCookie(name, value) {
            document.cookie = name + '=' + value + ';path=/;max-age=31536000;SameSite=Lax';
        }

        function toggleTheme() {
            const current = document.documentElement.getAttribute('data-theme');
            const next = current === 'dark' ? 'light' : 'dark';
            setCookie('gallery_mode', next);
            window.location = window.location.pathname;
        }

        function changeTheme() {
            setCookie('gallery_ds', document.getElementById('design-system').value);
            setCookie('gallery_preset', document.getElementById('preset').value);
            setCookie('gallery_mode', document.documentElement.getAttribute('data-theme') || 'light');
            window.location = window.location.pathname;
        }

        (function() {
            const mode = document.documentElement.getAttribute('data-theme');
            document.getElementById('theme-toggle').textContent = mode === 'dark' ? '\\u2600\\uFE0F' : '\\uD83C\\uDF19';
        })();

        function setPreview(mode, e) {
            const main = document.querySelector('.gallery-content');
            main.classList.remove('mobile', 'tablet', 'desktop');
            main.classList.add(mode);
            document.querySelectorAll('.gallery-toolbar button:not(.theme-toggle)').forEach(b => b.classList.remove('active'));
            if (e && e.target) e.target.classList.add('active');
        }

        /* dj-click interactivity shim (capture phase) */
        document.addEventListener('click', function(e) {
            const el = e.target.closest('[dj-click]');
            if (!el) return;
            if (el.hasAttribute('onclick')) return;

            const action = el.getAttribute('dj-click');
            const value = el.getAttribute('dj-value-value') || '';
            const preview = el.closest('.variant-preview');
            if (!preview) return;

            if (action === 'accordion_toggle') {
                const item = el.closest('.dj-accordion-item');
                if (item) {
                    const open = item.classList.toggle('dj-accordion-item--open');
                    el.setAttribute('aria-expanded', open ? 'true' : 'false');
                    const chevron = el.querySelector('.dj-accordion__chevron');
                    if (chevron) chevron.classList.toggle('dj-accordion__chevron--open');
                    // The panel is always drawn, hidden while closed (#4331).
                    const panel = item.querySelector('.dj-accordion__content');
                    if (panel) panel.hidden = !open;
                }
            }

            if (action === 'set_tab') {
                const tabs = el.closest('.dj-tabs');
                if (tabs) {
                    tabs.querySelectorAll('.dj-tab').forEach(t => t.classList.remove('dj-tab--active'));
                    el.classList.add('dj-tab--active');
                    const pane = tabs.querySelector('.dj-tabs__pane');
                    if (pane) pane.textContent = value.charAt(0).toUpperCase() + value.slice(1) + ' content.';
                }
            }

            if (action === 'toggle_dropdown' || action === 'dropdown_toggle') {
                const dd = el.closest('.dj-dropdown, .dj-dropdown-menu');
                if (dd) dd.classList.toggle('dj-dropdown--open');
            }

            if (action === 'close_modal') {
                const backdrop = preview.querySelector('.dj-modal-backdrop, .modal-overlay');
                if (backdrop) backdrop.style.display = 'none';
            }

            if (action === 'close_sheet') {
                const overlay = preview.querySelector('.sheet-overlay, .dj-sheet-overlay');
                const sheet = preview.querySelector('.sheet');
                if (overlay) { overlay.style.opacity = '0'; overlay.style.visibility = 'hidden'; }
                if (sheet) sheet.style.transform = 'translateX(100%)';
            }

            if (action.startsWith('toggle_')) {
                const wrapper = el.closest('[class*="split-button"], [class*="context-menu"], [class*="notification-popover"], [class*="popconfirm"]');
                if (wrapper) wrapper.classList.toggle('is-open');
            }

            if (action.startsWith('dismiss_') || action === 'close') {
                const target = el.closest('[class*="toast"], [class*="alert"], [class*="banner"], [class*="announcement"]');
                if (target) target.style.display = 'none';
            }
        }, true);

        (function() {
            const style = document.createElement('style');
            style.textContent = `
                .dj-accordion-item .dj-accordion__content { max-height: 0; overflow: hidden; transition: max-height 0.25s ease, padding 0.25s ease; padding: 0 1rem; }
                .dj-accordion-item--open .dj-accordion__content { max-height: 500px; padding: 0.75rem 1rem; }
                .dj-accordion__chevron { transition: transform 0.2s ease; display: inline-block; }
                .dj-accordion__chevron--open { transform: rotate(0deg); }
                .dj-accordion-item:not(.dj-accordion-item--open) .dj-accordion__chevron { transform: rotate(-90deg); }
                .dj-dropdown--open .dj-dropdown__menu { display: block !important; }
                .dj-dropdown__menu { display: none; }
            `;
            document.head.appendChild(style);
        })();
    </script>"""


def _gallery_template_backend() -> BaseEngine:
    """The template backend used to compile gallery snippets.

    The gallery used ``django.template.base.Template``, which compiles through
    ``Engine.get_default()`` and therefore REQUIRES a ``DjangoTemplates`` entry
    in ``TEMPLATES``. A project scaffolded by ``djust new`` — and djust's own
    demo — configures only ``djust.template.backend.DjustTemplateBackend``, so
    every snippet raised ``ImproperlyConfigured: No DjangoTemplates backend is
    configured`` and every component in the gallery rendered as the red
    "Render error" placeholder rather than the component.

    Both are Django template backends exposing the same
    ``from_string()`` / ``render()`` pair, so resolution prefers a
    ``DjangoTemplates`` backend when the project has one (it is the one that
    guarantees the widest tag support for an arbitrary snippet) and otherwise
    uses whatever the project configured first.

    The alias is read from ``EngineHandler.templates`` rather than assumed:
    Django derives it from the entry's ``NAME``, or from the backend path when
    ``NAME`` is absent — a lone ``DjustTemplateBackend`` registers as
    ``template_backend``, so indexing a hardcoded ``engines["django"]`` would
    raise ``KeyError`` and land right back at the "Render error" placeholder.
    """
    from django.core.exceptions import ImproperlyConfigured
    from django.template import engines

    django_backend = "django.template.backends.django.DjangoTemplates"
    configured = list(getattr(engines, "templates", {}).items())

    for alias, params in configured:
        if params.get("BACKEND") == django_backend:
            return cast(BaseEngine, engines[alias])

    if configured:
        return cast(BaseEngine, engines[configured[0][0]])

    raise ImproperlyConfigured("the component gallery needs at least one usable entry in TEMPLATES")


def _render_component_cards(
    components: List[Dict[str, Any]], extra_context: Optional[Dict[str, Any]] = None
) -> str:
    """Render component cards with variant previews. Returns HTML string.

    Args:
        components: List of component dicts with name, label, type, variants.
        extra_context: Optional dict merged into each template tag's render
            context.  Used by per-category gallery LiveViews to pass mixin state
            (e.g. ``{"active": "s1"}``) so interactive components reflect
            the current LiveView state.
    """
    parts = []
    for comp in components:
        anchor = comp["name"].lower().replace(" ", "-")
        comp_type = "tag" if comp["type"] == "tag" else "class"
        parts.append(f'<div class="component-card" id="{anchor}">')
        parts.append(
            f'<div class="component-card-header">'
            f"{comp['label']}"
            f'<span class="tag-badge">{comp_type}</span>'
            f"</div>"
        )

        for variant in comp["variants"]:
            rendered = ""
            if comp["type"] == "tag":
                try:
                    tpl_str = variant["template"]
                    # Compiled through the project's own backend — see
                    # _gallery_template_backend for why not `Template(...)`.
                    t = _gallery_template_backend().from_string(
                        "{% load djust_components %}" + tpl_str
                    )
                    ctx = dict(variant.get("context", {}))
                    if extra_context:
                        ctx.update(extra_context)
                    # `ctx` carries the gallery LiveView's mixin state (#3880).
                    with include_guard_scope():
                        rendered = t.render(ctx)
                except Exception:
                    logger.exception(
                        "gallery template render failed for variant %s",
                        variant.get("name", "unknown"),
                    )
                    rendered = '<div style="color:red;">Render error — see server logs</div>'
            elif comp["type"] == "class":
                try:
                    rendered = variant["render"]()
                except Exception:
                    logger.exception(
                        "gallery class render failed for variant %s",
                        variant.get("name", "unknown"),
                    )
                    rendered = '<div style="color:red;">Render error — see server logs</div>'

            parts.append('<div class="variant-section">')
            parts.append(f'<div class="variant-label">{variant["name"]}</div>')
            parts.append(f'<div class="variant-preview">{rendered}</div>')
            parts.append("</div>")

        parts.append("</div>")
    return "\n".join(parts)


def _render_sidebar(categories: Dict[str, Any], current_slug: Optional[str] = None) -> str:
    """Build sidebar HTML. Shows all categories; expands component links for current."""
    from .examples import CATEGORIES, CATEGORY_ORDER

    parts = []
    for slug in CATEGORY_ORDER:
        cat_label = CATEGORIES.get(slug, slug.title())
        comps = categories.get(cat_label, [])
        count = len(comps)

        if current_slug:
            active = ' class="active"' if slug == current_slug else ""
            parts.append(f'<h3><a href="../{slug}/"{active}>{cat_label} ({count})</a></h3>')
            if slug == current_slug:
                for comp in comps:
                    anchor = comp["name"].lower().replace(" ", "-")
                    parts.append(f'<a href="#{anchor}">{comp["label"]}</a>')
        else:
            parts.append(f'<h3><a href="{slug}/">{cat_label} ({count})</a></h3>')

    return "\n".join(parts)


def _assemble_page(
    mode: str, head: str, header: str, sidebar: str, content: str, scripts: str
) -> str:
    """Wrap sections into a full HTML document."""
    return f"""\
<!DOCTYPE html>
<html lang="en" data-theme="{mode}">
{head}
<body>
{header}
    <div class="gallery-body">
        <nav class="gallery-sidebar">
            {sidebar}
        </nav>
        <main class="gallery-content preview-container desktop">
            {content}
        </main>
    </div>
{scripts}
</body>
</html>"""


# ── Views ──


@gallery_access
def gallery_index_view(request: HttpRequest) -> HttpResponse:
    """Render the gallery landing page with category cards."""
    mode, theme_css, ds_options, preset_options = _resolve_theme(request)
    data = get_gallery_data()
    categories = data["categories"]

    head = _render_head(mode, theme_css)
    header = _render_header(ds_options, preset_options)
    sidebar = _render_sidebar(categories)
    scripts = _render_scripts()

    # Build category card grid
    from .examples import CATEGORIES, CATEGORY_ORDER

    cards = []
    for slug in CATEGORY_ORDER:
        cat_label = CATEGORIES.get(slug, slug.title())
        comps = categories.get(cat_label, [])
        count = len(comps)
        cards.append(
            f'<a class="category-card" href="{slug}/">'
            f"<h3>{cat_label}</h3>"
            f'<span class="count">{count} component{"s" if count != 1 else ""}</span>'
            f"</a>"
        )
    content = f'<h2>Categories</h2><div class="category-grid">{"".join(cards)}</div>'

    html = _assemble_page(mode, head, header, sidebar, content, scripts)
    return HttpResponse(html)


@gallery_access
def gallery_category_view(request: HttpRequest, category_slug: str) -> HttpResponse:
    """Render a single category's components."""
    from .examples import CATEGORIES, CATEGORY_ORDER

    if category_slug not in CATEGORIES:
        raise Http404(f"Unknown category: {escape(category_slug)}")

    mode, theme_css, ds_options, preset_options = _resolve_theme(request)
    data = get_gallery_data()
    categories = data["categories"]

    cat_label = CATEGORIES[category_slug]
    components = categories.get(cat_label, [])

    head = _render_head(mode, theme_css, title=f"{cat_label} — djust-components Gallery")
    header = _render_header(ds_options, preset_options)
    sidebar = _render_sidebar(categories, current_slug=category_slug)
    scripts = _render_scripts()

    # Breadcrumb
    breadcrumb = (
        f'<div class="gallery-breadcrumb">'
        f'<a href="../">Gallery</a> &rsaquo; {cat_label} ({len(components)} components)'
        f"</div>"
    )

    # Component cards
    cards_html = _render_component_cards(components)

    # Prev/next navigation
    idx = CATEGORY_ORDER.index(category_slug)
    prev_link = ""
    next_link = ""
    if idx > 0:
        prev_slug = CATEGORY_ORDER[idx - 1]
        prev_label = CATEGORIES.get(prev_slug, prev_slug.title())
        prev_link = f'<a href="../{prev_slug}/">&larr; {prev_label}</a>'
    if idx < len(CATEGORY_ORDER) - 1:
        next_slug = CATEGORY_ORDER[idx + 1]
        next_label = CATEGORIES.get(next_slug, next_slug.title())
        next_link = f'<a href="../{next_slug}/">{next_label} &rarr;</a>'
    nav = f'<div class="category-nav">{prev_link}<span></span>{next_link}</div>'

    content = f'{breadcrumb}\n<section class="category-section">\n<h2>{cat_label}</h2>\n{cards_html}\n</section>\n{nav}'

    html = _assemble_page(mode, head, header, sidebar, content, scripts)
    return HttpResponse(html)


@gallery_access
def gallery_view(request: HttpRequest) -> HttpResponse:
    """Render all components on a single page (legacy monolithic view).

    Kept for backward compatibility — use ``gallery_index_view`` and
    ``gallery_category_view`` for the per-category experience.
    """
    mode, theme_css, ds_options, preset_options = _resolve_theme(request)
    data = get_gallery_data()
    categories = data["categories"]

    head = _render_head(mode, theme_css)
    header = _render_header(ds_options, preset_options)
    scripts = _render_scripts()

    # Build sidebar with all component links
    sidebar_parts = []
    for cat_label, components in sorted(categories.items()):
        sidebar_parts.append(f"<h3>{cat_label}</h3>")
        for comp in components:
            anchor = comp["name"].lower().replace(" ", "-")
            sidebar_parts.append(f'<a href="#{anchor}">{comp["label"]}</a>')
    sidebar = "\n".join(sidebar_parts)

    # Build content with all categories
    content_parts = []
    for cat_label, components in sorted(categories.items()):
        content_parts.append(f'<section class="category-section" id="cat-{cat_label.lower()}">')
        content_parts.append(f"<h2>{cat_label}</h2>")
        content_parts.append(_render_component_cards(components))
        content_parts.append("</section>")
    content = "\n".join(content_parts)

    html = _assemble_page(mode, head, header, sidebar, content, scripts)
    return HttpResponse(html)
