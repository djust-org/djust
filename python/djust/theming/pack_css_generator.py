"""
CSS Generator for Theme Packs.

Generates complete CSS including icons, animations, patterns, interactions,
framework-aware component overrides, and all other styling dimensions from a ThemePack.
"""

from functools import lru_cache

from ..config import config as djust_config
from ._config import get_theme_config
from .theme_packs import ThemePack, get_theme_pack, get_design_system
from .theme_css_generator import CompleteThemeCSSGenerator


# ── Framework CSS: theme-variable-based overrides for CSS framework selectors ──
# These map djust theme variables (--primary, --border, --ring, etc.) onto the
# active framework's form, button, badge, and alert selectors so that switching
# themes automatically re-styles framework components.

_FRAMEWORK_CSS = {
    "bootstrap4": """/* Theme → Bootstrap 4 component overrides */

/* Forms */
.form-control { color: hsl(var(--foreground)); background-color: hsl(var(--input-background, var(--card))); border-color: hsl(var(--input, var(--border))); }
.form-control:focus { border-color: hsl(var(--ring, var(--primary))); box-shadow: 0 0 0 var(--form-focus-ring-width, 0.2rem) hsl(var(--ring, var(--primary)) / var(--form-focus-ring-opacity, 0.25)); }
.form-control::placeholder { color: hsl(var(--muted-foreground) / 0.6); }
.form-control:disabled { background-color: hsl(var(--muted) / 0.5); }
select.form-control { color: hsl(var(--foreground)); }
textarea.form-control { color: hsl(var(--foreground)); }

/* Labels */
label, .form-label { color: hsl(var(--foreground)); }

/* Checkboxes & Radios */
.form-check-input:checked { background-color: hsl(var(--primary)); border-color: hsl(var(--primary)); }
.custom-control-input:checked ~ .custom-control-label::before { background-color: hsl(var(--primary)); border-color: hsl(var(--primary)); }

/* Buttons */
.btn-primary { background-color: hsl(var(--primary)); border-color: hsl(var(--primary)); color: hsl(var(--primary-foreground)); }
.btn-primary:hover { background-color: hsl(var(--primary) / 0.9); border-color: hsl(var(--primary) / 0.9); }
.btn-primary:focus { box-shadow: 0 0 0 var(--form-focus-ring-width, 0.2rem) hsl(var(--primary) / var(--form-focus-ring-opacity, 0.25)); }
.btn-secondary { background-color: hsl(var(--secondary)); border-color: hsl(var(--border)); color: hsl(var(--secondary-foreground)); }
.btn-secondary:hover { background-color: hsl(var(--secondary) / 0.8); }
.btn-danger { background-color: hsl(var(--destructive)); border-color: hsl(var(--destructive)); color: hsl(var(--destructive-foreground)); }
.btn-success { background-color: hsl(var(--success)); border-color: hsl(var(--success)); color: hsl(var(--success-foreground)); }
.btn-warning { background-color: hsl(var(--warning)); border-color: hsl(var(--warning)); color: hsl(var(--warning-foreground)); }

/* Alerts */
.alert-info { background-color: hsl(var(--info) / 0.1); border-color: hsl(var(--info) / 0.3); color: hsl(var(--info-text)); }
.alert-success { background-color: hsl(var(--success) / 0.1); border-color: hsl(var(--success) / 0.3); color: hsl(var(--success-text)); }
.alert-warning { background-color: hsl(var(--warning) / 0.1); border-color: hsl(var(--warning) / 0.3); color: hsl(var(--warning-text)); }
.alert-danger { background-color: hsl(var(--destructive) / 0.1); border-color: hsl(var(--destructive) / 0.3); color: hsl(var(--destructive-text)); }

/* Cards */
.card { background-color: hsl(var(--card)); color: hsl(var(--card-foreground)); border-color: hsl(var(--border)); }

/* Tables */
.table { color: hsl(var(--foreground)); }
.table th { color: hsl(var(--foreground)); }
.table td { border-color: hsl(var(--border)); }
.table thead th { border-color: hsl(var(--border)); }

/* Links */
a { color: hsl(var(--link)); }
a:hover { color: hsl(var(--link-hover)); }

/* Text utilities */
.text-muted { color: hsl(var(--muted-foreground)) !important; }
.text-primary { color: hsl(var(--primary-text)) !important; }
.text-danger { color: hsl(var(--destructive-text)) !important; }
.text-success { color: hsl(var(--success-text)) !important; }
.text-warning { color: hsl(var(--warning-text)) !important; }

/* Borders */
.border { border-color: hsl(var(--border)) !important; }
hr { border-color: hsl(var(--border)); }
""",
    "bootstrap5": """/* Theme → Bootstrap 5 component overrides */

/* Forms */
.form-control { color: hsl(var(--foreground)); background-color: hsl(var(--input-background, var(--card))); border-color: hsl(var(--input, var(--border))); }
.form-control:focus { border-color: hsl(var(--ring, var(--primary))); box-shadow: 0 0 0 var(--form-focus-ring-width, 0.25rem) hsl(var(--ring, var(--primary)) / var(--form-focus-ring-opacity, 0.25)); }
.form-control::placeholder { color: hsl(var(--muted-foreground) / 0.6); }
.form-select { color: hsl(var(--foreground)); background-color: hsl(var(--input-background, var(--card))); border-color: hsl(var(--input, var(--border))); }
.form-select:focus { border-color: hsl(var(--ring, var(--primary))); box-shadow: 0 0 0 0.25rem hsl(var(--ring, var(--primary)) / 0.25); }
.form-check-input:checked { background-color: hsl(var(--primary)); border-color: hsl(var(--primary)); }

/* Buttons */
.btn-primary { --bs-btn-bg: hsl(var(--primary)); --bs-btn-border-color: hsl(var(--primary)); --bs-btn-color: hsl(var(--primary-foreground)); }
.btn-secondary { --bs-btn-bg: hsl(var(--secondary)); --bs-btn-border-color: hsl(var(--border)); --bs-btn-color: hsl(var(--secondary-foreground)); }

/* Alerts */
.alert-info { background-color: hsl(var(--info) / 0.1); border-color: hsl(var(--info) / 0.3); color: hsl(var(--info-text)); }
.alert-success { background-color: hsl(var(--success) / 0.1); border-color: hsl(var(--success) / 0.3); color: hsl(var(--success-text)); }
.alert-warning { background-color: hsl(var(--warning) / 0.1); border-color: hsl(var(--warning) / 0.3); color: hsl(var(--warning-text)); }
.alert-danger { background-color: hsl(var(--destructive) / 0.1); border-color: hsl(var(--destructive) / 0.3); color: hsl(var(--destructive-text)); }

/* Cards */
.card { background-color: hsl(var(--card)); color: hsl(var(--card-foreground)); border-color: hsl(var(--border)); }

/* Links */
a { color: hsl(var(--link)); }
a:hover { color: hsl(var(--link-hover)); }
""",
}


class ThemePackCSSGenerator:
    """Generates CSS for complete theme packs."""

    def __init__(self, pack_name: str):
        """Initialize with a theme pack name."""
        pack = get_theme_pack(pack_name)
        if not pack:
            raise ValueError(f"Theme pack '{pack_name}' not found")
        self.pack: ThemePack = pack

        # Initialize base theme generator
        self.theme_generator = CompleteThemeCSSGenerator(
            theme_name=self.pack.design_theme, color_preset=self.pack.color_preset
        )

    def generate_css(self) -> str:
        """Generate complete CSS for the theme pack."""
        # Base theme CSS (already layer-wrapped by CompleteThemeCSSGenerator)
        base_css = self.theme_generator.generate_css()

        # Design system tokens (typography, layout, surface, animation)
        ds_css = self._generate_design_system_vars()

        pack_css = self.generate_pack_additions()

        parts = [
            f"/* Theme Pack: {self.pack.display_name} */",
            f"/* {self.pack.description} */",
            "",
            "/* Base Theme CSS */",
            base_css,
            "",
            "/* Design System Tokens */",
            ds_css,
            "",
        ]

        parts.append(pack_css)

        return "\n".join(parts)

    def generate_pack_additions(self) -> str:
        """The pack's own icon, animation, pattern, interaction and illustration styles, in the
        ``theme`` layer when CSS layers are on. The deferred stylesheet carries them too."""
        pack_parts = [
            "/* Icon Styles */",
            self._generate_icon_css(),
            "",
            "/* Animation Styles */",
            self._generate_animation_css(),
            "",
            "/* Pattern Styles */",
            self._generate_pattern_css(),
            "",
            "/* Interaction Styles */",
            self._generate_interaction_css(),
            "",
            "/* Illustration Styles */",
            self._generate_illustration_css(),
        ]
        pack_css = "\n".join(pack_parts)
        if get_theme_config().get("use_css_layers", True):
            return f"@layer theme {{\n{pack_css}\n}}"
        return pack_css

    def _generate_framework_css(self) -> str:
        """Generate theme-aware CSS overrides for the active CSS framework.

        Maps djust theme variables (--primary, --border, --ring, etc.) onto the
        framework's form, button, badge, and alert selectors. This makes
        framework components respond to theme switches automatically.

        Returns empty string if no framework CSS is defined for the active framework.
        """
        framework = djust_config.get("css_framework", "bootstrap5")
        return _FRAMEWORK_CSS.get(framework, "")

    def _generate_design_system_vars(self) -> str:
        """Generate :root CSS variables from the pack's DesignSystem."""
        ds = get_design_system(self.pack.design_theme)
        if not ds:
            return ""

        typo = ds.typography
        layout = ds.layout
        surface = ds.surface
        anim = ds.animation

        shape_map = {
            "sharp": "0px",
            "rounded": "var(--border-radius-md)",
            "pill": "9999px",
            "organic": "var(--border-radius-lg)",
        }

        lines = [
            ":root {",
            "  /* Design System: Typography */",
            f"  --font-heading: {typo.heading_font};",
            f"  --font-body: {typo.body_font};",
            f"  --font-size-base: {typo.base_size};",
            f"  --font-scale: {typo.heading_scale};",
            f"  --line-height: {typo.line_height};",
            f"  --font-weight-heading: {typo.heading_weight};",
            f"  --font-weight-section: {typo.section_heading_weight};",
            f"  --font-weight-body: {typo.body_weight};",
            f"  --letter-spacing: {typo.letter_spacing};",
            f"  --body-line-height: {typo.body_line_height};",
            f"  --prose-max-width: {typo.prose_max_width};",
            f"  --badge-radius: {typo.badge_radius};",
            f"  --form-label-weight: {typo.form_label_weight};",
            f"  --form-label-size: {typo.form_label_size};",
            "",
            "  /* Design System: Layout */",
            f"  --space-unit: {layout.space_unit};",
            f"  --space-scale: {layout.space_scale};",
            f"  --border-radius-sm: {layout.border_radius_sm};",
            f"  --border-radius-md: {layout.border_radius_md};",
            f"  --border-radius-lg: {layout.border_radius_lg};",
            "  /* Aliases for djust-components compatibility */",
            f"  --radius: {layout.border_radius_md};",
            f"  --radius-sm: {layout.border_radius_sm};",
            f"  --radius-md: {layout.border_radius_md};",
            f"  --radius-lg: {layout.border_radius_lg};",
            f"  --container-width: {layout.container_width};",
            f"  --grid-gap: {layout.grid_gap};",
            f"  --section-spacing: {layout.section_spacing};",
            f"  --form-group-margin: {layout.form_group_margin};",
            f"  --form-group-gap: {layout.form_group_gap};",
            f"  --form-focus-ring-width: {layout.form_focus_ring_width};",
            f"  --form-focus-ring-opacity: {layout.form_focus_ring_opacity};",
            f"  --button-radius: {shape_map.get(layout.button_shape, layout.border_radius_md)};",
            f"  --card-radius: {shape_map.get(layout.card_shape, layout.border_radius_lg)};",
            f"  --input-radius: {shape_map.get(layout.input_shape, layout.border_radius_sm)};",
            "",
            "  /* Design System: Hero */",
            f"  --hero-padding-top: {layout.hero_padding_top};",
            f"  --hero-padding-bottom: {layout.hero_padding_bottom};",
            f"  --hero-line-height: {layout.hero_line_height};",
            f"  --hero-max-width: {layout.hero_max_width};",
            "",
            "  /* Design System: Surfaces */",
            f"  --shadow-sm: {surface.shadow_sm};",
            f"  --shadow-md: {surface.shadow_md};",
            f"  --shadow-lg: {surface.shadow_lg};",
            f"  --border-width: {surface.border_width};",
            f"  --border-style: {surface.border_style};",
            f"  --backdrop-blur: {surface.backdrop_blur};",
        ]

        # Glass surface treatment gets card opacity + blur
        if surface.surface_treatment == "glass":
            lines.extend(
                [
                    "  --card-opacity: 0.7;",
                    f"  --card-blur: {surface.backdrop_blur};",
                ]
            )

        lines.extend(
            [
                "",
                "  /* Design System: Animation */",
                f"  --duration-fast: {anim.duration_fast};",
                f"  --duration-normal: {anim.duration_normal};",
                f"  --duration-slow: {anim.duration_slow};",
                f"  --easing: {anim.easing};",
            ]
        )

        if anim.hover_scale != 1.0:
            lines.append(f"  --hover-scale: {anim.hover_scale};")
        if anim.hover_translate_y != "0px":
            lines.append(f"  --hover-translate-y: {anim.hover_translate_y};")

        lines.append("}")
        return "\n".join(lines)

    #: An icon style must not reach a component's own artwork. These rules
    #: carry ``!important`` (they have to beat the ``fill`` / ``stroke``
    #: attributes an inline icon writes), so an unscoped ``svg`` selector
    #: repainted every chart djust ships: bars lost their fill and became
    #: outlines, and ``stroke: currentColor`` on the root ``<svg>`` inherited
    #: into ``<text>``, which is why the labels rendered stroked as well as
    #: filled and read as too bold.
    #:
    #: djust's graphic components name their drawing surface
    #: ``dj-<component>__svg`` and its icons ``dj-<component>__icon`` or
    #: ``dj-icon``, so one exclusion separates the two. A host's own inline
    #: icons keep the treatment, which is the point of the setting.
    GRAPHIC_SVG = ':not([class*="__svg"])'

    def _generate_icon_css(self) -> str:
        """Generate CSS for icon styling."""
        icon = self.pack.icon_style
        svg = f"svg{self.GRAPHIC_SVG}"

        # Base icon CSS that applies to all SVGs
        base_css = f"""
:root {{
  --icon-stroke-width: {icon.stroke_width};
  --icon-corner-rounding: {icon.corner_rounding};
  --icon-size-scale: {icon.size_scale};
}}

/* Apply icon styles to SVG icons — never to a component's own artwork */
{svg} {{
  stroke-width: {icon.stroke_width};
}}
"""

        # Style-specific CSS modifications with !important to override inline SVG attributes
        style_css = ""
        if icon.style == "filled":
            style_css = f"""
/* Filled icon style */
{svg} {{
  fill: currentColor !important;
  stroke: none !important;
}}
{svg} path, {svg} circle, {svg} rect, {svg} polygon, {svg} line {{
  fill: currentColor !important;
  stroke: none !important;
}}
"""
        elif icon.style == "outlined":
            style_css = f"""
/* Outlined icon style */
{svg} {{
  fill: none !important;
  stroke: currentColor !important;
  stroke-width: {icon.stroke_width} !important;
  stroke-linecap: round !important;
  stroke-linejoin: round !important;
}}
{svg} path, {svg} circle, {svg} rect, {svg} polygon, {svg} line {{
  fill: none !important;
  stroke: currentColor !important;
}}
"""
        elif icon.style == "rounded":
            style_css = f"""
/* Rounded icon style */
{svg} {{
  fill: currentColor !important;
  stroke: none !important;
  stroke-width: {icon.stroke_width} !important;
  stroke-linecap: round !important;
  stroke-linejoin: round !important;
}}
{svg} path, {svg} circle, {svg} rect, {svg} polygon, {svg} line {{
  fill: currentColor !important;
  stroke: none !important;
}}
/* Add slight rounding to shapes */
{svg} rect {{
  rx: 2 !important;
}}
"""
        elif icon.style == "sharp":
            style_css = f"""
/* Sharp icon style */
{svg} {{
  fill: currentColor !important;
  stroke: currentColor !important;
  stroke-width: {icon.stroke_width} !important;
  stroke-linecap: square !important;
  stroke-linejoin: miter !important;
}}
{svg} path, {svg} circle, {svg} rect, {svg} polygon, {svg} line {{
  fill: currentColor !important;
  stroke: currentColor !important;
  stroke-width: {icon.stroke_width} !important;
}}
"""
        elif icon.style == "thin":
            style_css = f"""
/* Thin icon style */
{svg} {{
  fill: none !important;
  stroke: currentColor !important;
  stroke-width: {icon.stroke_width} !important;
  stroke-linecap: round !important;
  stroke-linejoin: round !important;
}}
{svg} path, {svg} circle, {svg} rect, {svg} polygon, {svg} line {{
  fill: none !important;
  stroke: currentColor !important;
  stroke-width: {icon.stroke_width} !important;
}}
"""

        return base_css + style_css

    def _generate_animation_css(self) -> str:
        """Generate CSS for animations and transitions."""
        anim = self.pack.animation_style

        hover_css = ""
        if anim.hover_effect == "lift":
            hover_css = f"""
.btn:hover, .card:hover {{
  transform: translateY({anim.hover_translate_y});
  box-shadow: 0 8px 16px rgba(0,0,0,0.1);
}}
"""
        elif anim.hover_effect == "scale":
            hover_css = f"""
.btn:hover, .card:hover {{
  transform: scale({anim.hover_scale});
}}
"""
        elif anim.hover_effect == "glow":
            hover_css = """
.btn:hover, .card:hover {
  box-shadow: 0 0 20px hsl(var(--primary) / 0.5);
}
"""

        click_css = ""
        if anim.click_effect == "ripple":
            click_css = """
.btn:active {
  position: relative;
  overflow: hidden;
}

.btn:active::after {
  content: '';
  position: absolute;
  inset: 0;
  background: radial-gradient(circle, hsl(var(--primary-foreground) / 0.3) 0%, transparent 70%);
  animation: ripple 0.6s ease-out;
}

@keyframes ripple {
  to {
    transform: scale(2);
    opacity: 0;
  }
}
"""
        elif anim.click_effect == "pulse":
            click_css = """
.btn:active {
  animation: pulse 0.3s ease-out;
}

@keyframes pulse {
  0%, 100% { transform: scale(1); }
  50% { transform: scale(0.95); }
}
"""
        elif anim.click_effect == "bounce":
            click_css = """
.btn:active {
  animation: bounce 0.4s ease-out;
}

@keyframes bounce {
  0%, 100% { transform: scale(1); }
  50% { transform: scale(0.9); }
  75% { transform: scale(1.05); }
}
"""

        entrance_css = ""
        if anim.entrance_effect == "fade":
            entrance_css = """
@keyframes entrance-fade {{
  from {{ opacity: 0; }}
  to {{ opacity: 1; }}
}}

.animate-in {{
  animation: entrance-fade {duration_fast} {easing};
}}
""".format(duration_fast=anim.duration_fast, easing=anim.easing)
        elif anim.entrance_effect == "slide":
            entrance_css = """
@keyframes entrance-slide {{
  from {{
    opacity: 0;
    transform: translateY(20px);
  }}
  to {{
    opacity: 1;
    transform: translateY(0);
  }}
}}

.animate-in {{
  animation: entrance-slide {duration_normal} {easing};
}}
""".format(duration_normal=anim.duration_normal, easing=anim.easing)
        elif anim.entrance_effect == "scale":
            entrance_css = """
@keyframes entrance-scale {{
  from {{
    opacity: 0;
    transform: scale(0.9);
  }}
  to {{
    opacity: 1;
    transform: scale(1);
  }}
}}

.animate-in {{
  animation: entrance-scale {duration_fast} {easing};
}}
""".format(duration_fast=anim.duration_fast, easing=anim.easing)

        return f"""
:root {{
  --anim-duration-fast: {anim.duration_fast};
  --anim-duration-normal: {anim.duration_normal};
  --anim-duration-slow: {anim.duration_slow};
  --anim-easing: {anim.easing};
}}

* {{
  transition-duration: var(--anim-duration-fast);
  transition-timing-function: var(--anim-easing);
}}

{hover_css}

{click_css}

{entrance_css}

/* Loading states */
.loading-spinner {{
  display: inline-block;
  width: 1rem;
  height: 1rem;
  border: 2px solid hsl(var(--primary) / 0.3);
  border-top-color: hsl(var(--primary));
  border-radius: 50%;
  animation: spin {anim.duration_normal} linear infinite;
}}

@keyframes spin {{
  to {{ transform: rotate(360deg); }}
}}
"""

    def _generate_pattern_css(self) -> str:
        """Generate CSS for background patterns."""
        pattern = self.pack.pattern_style

        pattern_bg = ""
        if pattern.background_pattern == "dots":
            pattern_bg = f"""
body::before {{
  content: '';
  position: fixed;
  inset: 0;
  background-image: radial-gradient(circle, hsl(var(--foreground)) 1px, transparent 1px);
  background-size: {pattern.pattern_scale} {pattern.pattern_scale};
  opacity: {pattern.pattern_opacity};
  pointer-events: none;
  z-index: -1;
}}
"""
        elif pattern.background_pattern == "grid":
            pattern_bg = f"""
body::before {{
  content: '';
  position: fixed;
  inset: 0;
  background-image:
    linear-gradient(hsl(var(--foreground) / {pattern.pattern_opacity}) 1px, transparent 1px),
    linear-gradient(90deg, hsl(var(--foreground) / {pattern.pattern_opacity}) 1px, transparent 1px);
  background-size: {pattern.pattern_scale} {pattern.pattern_scale};
  pointer-events: none;
  z-index: -1;
}}
"""
        elif pattern.background_pattern == "noise":
            pattern_bg = f"""
body::before {{
  content: '';
  position: fixed;
  inset: 0;
  background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 200 200' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='noise'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23noise)'/%3E%3C/svg%3E");
  opacity: {pattern.pattern_opacity};
  pointer-events: none;
  z-index: -1;
}}
"""
        elif pattern.background_pattern == "gradient":
            pattern_bg = f"""
body::before {{
  content: '';
  position: fixed;
  inset: 0;
  background: linear-gradient(135deg,
    hsl(var(--primary) / {pattern.pattern_opacity}) 0%,
    hsl(var(--secondary) / {pattern.pattern_opacity}) 100%);
  pointer-events: none;
  z-index: -1;
}}
"""

        surface_css = ""
        if pattern.surface_style == "glass":
            surface_css = f"""
.card, .modal, .dropdown {{
  background: hsl(var(--card) / 0.8);
  backdrop-filter: blur({pattern.backdrop_blur});
  -webkit-backdrop-filter: blur({pattern.backdrop_blur});
}}
"""
        elif pattern.surface_style == "neumorphic":
            surface_css = """
.card {
  background: hsl(var(--background));
  box-shadow:
    8px 8px 16px hsl(var(--foreground) / 0.1),
    -8px -8px 16px hsl(var(--background) / 1);
}
"""

        return f"""
{pattern_bg}

{surface_css}
"""

    def _generate_interaction_css(self) -> str:
        """Generate CSS for user interactions."""
        interact = self.pack.interaction_style

        button_hover = ""
        if interact.button_hover == "lift":
            button_hover = "transform: translateY(-2px); box-shadow: 0 4px 8px rgba(0,0,0,0.1);"
        elif interact.button_hover == "scale":
            button_hover = "transform: scale(1.05);"
        elif interact.button_hover == "glow":
            button_hover = "box-shadow: 0 0 16px hsl(var(--primary) / 0.5);"
        elif interact.button_hover == "darken":
            button_hover = "filter: brightness(0.9);"

        link_hover = ""
        if interact.link_hover == "underline":
            link_hover = "text-decoration: underline;"
        elif interact.link_hover == "color":
            link_hover = "color: hsl(var(--primary-text));"
        elif interact.link_hover == "background":
            link_hover = "background-color: hsl(var(--primary) / 0.1);"

        card_hover = ""
        if interact.card_hover == "lift":
            card_hover = "transform: translateY(-4px); box-shadow: 0 8px 16px rgba(0,0,0,0.1);"
        elif interact.card_hover == "scale":
            card_hover = "transform: scale(1.02);"
        elif interact.card_hover == "border":
            card_hover = "border-color: hsl(var(--primary));"
        elif interact.card_hover == "shadow":
            card_hover = "box-shadow: 0 4px 12px rgba(0,0,0,0.1);"

        focus_css = ""
        if interact.focus_style == "ring":
            focus_css = f"""
*:focus-visible {{
  outline: none;
  box-shadow: 0 0 0 2px hsl(var(--background)),
              0 0 0 calc(2px + {interact.focus_ring_width}) hsl(var(--ring));
}}
"""
        elif interact.focus_style == "outline":
            focus_css = f"""
*:focus-visible {{
  outline: {interact.focus_ring_width} solid hsl(var(--ring));
  outline-offset: 2px;
}}
"""
        elif interact.focus_style == "glow":
            focus_css = """
*:focus-visible {
  outline: 2px solid hsl(var(--ring));
  outline-offset: 2px;
  box-shadow: 0 0 0 3px hsl(var(--ring) / 0.3);
}
"""
        elif interact.focus_style == "underline":
            focus_css = """
*:focus-visible {
  outline: none;
  text-decoration: underline;
  text-decoration-color: hsl(var(--ring));
  text-decoration-thickness: 2px;
  text-underline-offset: 4px;
}
"""

        return f"""
.btn:hover {{
  {button_hover}
}}

a:hover {{
  {link_hover}
}}

.card:hover {{
  {card_hover}
}}

{focus_css}

button, a, .clickable {{
  cursor: pointer;
  font-family: inherit;
}}
"""

    def _generate_illustration_css(self) -> str:
        """Generate CSS for illustrations and images."""
        illust = self.pack.illustration_style

        filter_css = ""
        if illust.image_filter == "grayscale":
            filter_css = "filter: grayscale(100%);"
        elif illust.image_filter == "sepia":
            filter_css = "filter: sepia(60%);"
        elif illust.image_filter == "vibrant":
            filter_css = "filter: saturate(1.3) contrast(1.1);"
        elif illust.image_filter == "duotone":
            filter_css = "filter: grayscale(100%) contrast(1.2) brightness(0.9);"

        return f"""
img, .illustration {{
  border-radius: {illust.image_border_radius};
  {filter_css}
}}

.aspect-preferred {{
  aspect-ratio: {illust.preferred_aspect.replace(":", " / ")};
}}

.illustration-{illust.illustration_type} {{
  /* Style hint for illustration type: {illust.illustration_type} */
}}
"""


@lru_cache(maxsize=64)
def generate_pack_css(pack_name: str) -> str:
    """
    Generate complete CSS for a theme pack (cached).

    Results are cached by pack_name. Use ``clear_css_cache()``
    to invalidate during development.

    Args:
        pack_name: Name of the theme pack

    Returns:
        Complete CSS string for the theme pack
    """
    generator = ThemePackCSSGenerator(pack_name)
    return generator.generate_css()
