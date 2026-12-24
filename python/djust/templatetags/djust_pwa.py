"""
Django template tags for PWA/offline support.

Provides tags for generating PWA manifest, service worker registration,
and offline-aware UI elements.

Usage:
    {% load djust_pwa %}

    <!-- Generate PWA manifest link -->
    {% djust_pwa_manifest name="My App" theme_color="#007bff" %}

    <!-- Register service worker -->
    {% djust_sw_register %}

    <!-- Offline status indicator -->
    {% djust_offline_indicator %}
"""

import json
import logging
import re
from typing import Any
from urllib.parse import quote

from django import template
from django.conf import settings
from django.template.context import Context
from django.utils.html import escape, format_html
from django.utils.safestring import SafeString, mark_safe

from ..config import get_djust_config
from ..utils import get_csp_nonce

register = template.Library()

logger = logging.getLogger(__name__)

# A CSS colour as a PWA tag takes it: ``#007bff``, ``red``, ``rgb(0, 0, 0)``,
# ``hsl(210 50% 40% / 0.5)``. A character class rather than a colour grammar:
# the point is that a value which is not colour-shaped (markup, quotes, a
# newline, a ``{%``) is refused before it reaches ``<meta content>`` or the
# manifest, not that every CSS spelling is parsed (#3824). Output escaping is
# the control that keeps a value inert; this is the shape check on top of it.
_COLOR_RE = re.compile(r"[#A-Za-z0-9(),.%/+\- ]{1,64}")

# URL schemes a service-worker URL must never carry. ``register()`` refuses
# them in a browser anyway; refusing them here keeps them out of the page.
_REFUSED_SW_SCHEMES = ("javascript:", "data:", "vbscript:", "blob:")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _checked_color(value: str | None, param: str) -> str | None:
    """Return ``value`` if it is colour-shaped, else ``None`` (use the default).

    ``None`` and ``""`` pass through as "not given", so the caller's
    ``value or default`` fallback applies. An invalid value is logged by
    parameter NAME only: the value is untrusted text and does not belong in a
    log line.
    """
    if not value:
        return value
    if _COLOR_RE.fullmatch(str(value)):
        return value
    logger.warning("djust_pwa: ignoring a %s that is not a colour", param)
    return None


def _checked_sw_url(value: str | None) -> str | None:
    """Return ``value`` if it is usable as a service-worker URL, else ``None``."""
    if not value:
        return value
    text = str(value)
    # Browsers drop tabs/newlines/spaces inside a scheme, so look at the
    # compacted form, not the written one.
    compact = re.sub(r"[\x00-\x20]", "", text).lower()
    if _CONTROL_CHARS_RE.search(text) or compact.startswith(_REFUSED_SW_SCHEMES):
        logger.warning("djust_pwa: ignoring a sw_url that is not a service-worker URL")
        return None
    return value


def _nonce_attr(context: Context | None) -> str:
    """Return ``' nonce="..."'`` if the context's request has a CSP nonce, else ``''``.

    Used by the PWA inline-script/style tags so apps can drop ``'unsafe-inline'``
    from their CSP when django-csp is configured with ``CSP_INCLUDE_NONCE_IN``
    (see #655).
    """
    request = context.get("request") if context else None
    nonce = get_csp_nonce(request)
    return f' nonce="{escape(nonce)}"' if nonce else ""


_SCRIPT_JSON_ESCAPES = str.maketrans(
    {"<": "\\u003C", ">": "\\u003E", "&": "\\u0026", "\u2028": "\\u2028", "\u2029": "\\u2029"}
)


def _script_json(value: str) -> str:
    """Encode a JS string without allowing HTML to terminate its script element."""
    return json.dumps(value).translate(_SCRIPT_JSON_ESCAPES)


@register.simple_tag
def djust_pwa_manifest(
    name: str | None = None,
    short_name: str | None = None,
    description: str | None = None,
    theme_color: str | None = None,
    background_color: str | None = None,
    display: str = "standalone",
    start_url: str = "/",
    icons: list[dict[str, Any]] | None = None,
) -> SafeString:
    """
    Generate a PWA manifest as an inline <link> tag with data URI.

    This creates a manifest.json inline, so you don't need a separate file.
    For more control, use the generate_sw command which creates manifest.json.

    Args:
        name: Full app name (default: from settings or "djust App")
        short_name: Short app name (default: from settings or "djust")
        description: App description
        theme_color: Theme color for browser chrome (default: "#007bff")
        background_color: Background color for splash screen (default: "#ffffff")
        display: Display mode (standalone, fullscreen, minimal-ui, browser)
        start_url: Starting URL when launched (default: "/")
        icons: List of icon dicts with src, sizes, type keys

    Returns:
        HTML link tag for the manifest

    Example:
        {% load djust_pwa %}
        <head>
            {% djust_pwa_manifest name="My App" theme_color="#007bff" %}
        </head>
    """
    theme_color = _checked_color(theme_color, "theme_color")
    background_color = _checked_color(background_color, "background_color")
    manifest = {
        "name": name or get_djust_config().get("PWA_NAME", "djust App"),
        "short_name": short_name or get_djust_config().get("PWA_SHORT_NAME", "djust"),
        "description": description
        or get_djust_config().get("PWA_DESCRIPTION", "A djust-powered app"),
        "start_url": start_url,
        "display": display,
        "background_color": background_color
        or get_djust_config().get("PWA_BACKGROUND_COLOR", "#ffffff"),
        "theme_color": theme_color or get_djust_config().get("PWA_THEME_COLOR", "#007bff"),
    }

    if icons:
        manifest["icons"] = icons
    else:
        # Default icons
        static_url = getattr(settings, "STATIC_URL", "/static/")
        manifest["icons"] = [
            {
                "src": f"{static_url}icons/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
            },
            {
                "src": f"{static_url}icons/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
            },
        ]

    # Generate data URI
    manifest_json = json.dumps(manifest)
    data_uri = f"data:application/manifest+json,{quote(manifest_json)}"

    # Also add theme-color meta tag - escape the theme color for HTML attribute safety
    theme_meta = format_html(
        '<meta name="theme-color" content="{}">',
        manifest["theme_color"],
    )

    # Build the manifest link tag with format_html to avoid mark_safe(% ...) anti-pattern
    manifest_link = format_html(
        '<link rel="manifest" href="{}">',
        data_uri,
    )
    return format_html("{}\n{}", theme_meta, manifest_link)


@register.simple_tag(takes_context=True)
def djust_sw_register(
    context: Context,
    sw_url: str | None = None,
    scope: str = "/",
) -> SafeString:
    """
    Generate JavaScript to register the service worker.

    Args:
        context: Template context (used to read ``request.csp_nonce`` for
            nonce-based CSP — see #655). Injected automatically by Django.
        sw_url: URL to the service worker (default: "/sw.js" or STATIC_URL/sw.js)
        scope: Service worker scope (default: "/")

    Returns:
        Script tag with service worker registration code

    Example:
        {% load djust_pwa %}
        {% djust_sw_register %}
    """
    sw_url = _checked_sw_url(sw_url)
    if not sw_url:
        static_url = getattr(settings, "STATIC_URL", "/static/")
        sw_url = "%ssw.js" % static_url

    safe_sw_url = _script_json(sw_url)
    safe_scope = _script_json(scope)

    nonce_attr = _nonce_attr(context)  # #655

    script = """<script%s>
if ('serviceWorker' in navigator) {
    window.addEventListener('load', function() {
        navigator.serviceWorker.register(%s, { scope: %s })
            .then(function(registration) {
                // Check for updates periodically
                setInterval(function() {
                    registration.update();
                }, 60 * 60 * 1000); // Every hour

                // Handle updates
                registration.addEventListener('updatefound', function() {
                    var newWorker = registration.installing;
                    newWorker.addEventListener('statechange', function() {
                        if (newWorker.state === 'installed' && navigator.serviceWorker.controller) {
                            // New version available
                            if (window.djust && window.djust.offline) {
                                window.djust.offline.onUpdateAvailable(registration);
                            }
                        }
                    });
                });
            })
            .catch(function(error) {
                if (window.djust && window.djust.reportError) {
                    window.djust.reportError('ServiceWorker registration failed', error);
                }
            });
    });
}
</script>""" % (nonce_attr, safe_sw_url, safe_scope)
    return mark_safe(script)


@register.simple_tag(takes_context=True)
def djust_offline_indicator(
    context: Context,
    online_text: str = "Online",
    offline_text: str = "Offline",
    online_class: str = "djust-status-online",
    offline_class: str = "djust-status-offline",
    show_when: str = "offline",
) -> SafeString:
    """
    Render an offline status indicator element.

    The client (``52-offline-state.js``) keeps ``djust-online`` /
    ``djust-offline`` on ``<body>`` from the browser's network state, and on
    every change swaps the indicator's text to ``online_text`` /
    ``offline_text`` and its class to ``online_class`` / ``offline_class``.
    The server renders the state ``show_when`` implies (offline for
    ``"offline"``, online otherwise) so the first paint matches it.

    Visibility is CSS on the body classes, not an inline style:
    ``show_when="offline"`` adds ``dj-offline-show`` and this tag's own
    ``<style>`` hides the indicator unless the body is ``djust-offline``;
    ``show_when="online"`` adds ``dj-offline-hide``, which the directive CSS
    from ``{% djust_pwa_head %}`` / ``{% djust_offline_styles %}`` hides when
    offline.

    Args:
        online_text: Text to show when online
        offline_text: Text to show when offline
        online_class: CSS class(es) applied when online
        offline_class: CSS class(es) applied when offline
        show_when: When to show the indicator ("always", "offline", "online")

    Returns:
        HTML for the status indicator

    Example:
        {% load djust_pwa %}
        {% djust_offline_indicator offline_text="You are offline" %}
    """
    # Determine visibility attributes based on show_when
    # #3051: no inline ``display: none`` — nothing ever removed it, so the
    # offline indicator never appeared. The ``<style>`` below hides it while
    # the body is not ``djust-offline`` (including before the client runs).
    if show_when == "offline":
        visibility = "dj-offline-show"
    elif show_when == "online":
        visibility = "dj-offline-hide"
    else:
        visibility = ""

    # Escape all user-provided values for safe HTML injection
    safe_online_text = escape(online_text)
    safe_offline_text = escape(offline_text)
    safe_online_class = escape(online_class)
    safe_offline_class = escape(offline_class)
    display_text = safe_offline_text if show_when == "offline" else safe_online_text
    # The status class matching the rendered text, so the first paint is
    # styled before the client syncs it to the real network state (#3051).
    initial_class = safe_offline_class if show_when == "offline" else safe_online_class
    indicator_class = "djust-offline-indicator"
    if initial_class.strip():
        indicator_class += " " + initial_class.strip()

    indicator_html = """<div class="%s" %s
     data-online-text="%s"
     data-offline-text="%s"
     data-online-class="%s"
     data-offline-class="%s">
    <span class="djust-indicator-dot"></span>
    <span class="djust-indicator-text">%s</span>
</div>""" % (
        indicator_class,
        visibility,
        safe_online_text,
        safe_offline_text,
        safe_online_class,
        safe_offline_class,
        display_text,
    )

    # #655: nonce the inline <style> so apps can drop 'unsafe-inline' from CSP.
    nonce_attr = _nonce_attr(context)
    indicator_css = (
        (
            """<style%s>
.djust-offline-indicator {"""
            % nonce_attr
        )
        + """
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 9999px;
    font-size: 12px;
    font-weight: 500;
    transition: all 0.3s ease;
}
.djust-indicator-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    transition: background-color 0.3s ease;
}
.djust-status-online {
    background-color: #d1fae5;
    color: #065f46;
}
.djust-status-online .djust-indicator-dot {
    background-color: #10b981;
}
.djust-status-offline {
    background-color: #fee2e2;
    color: #991b1b;
}
.djust-status-offline .djust-indicator-dot {
    background-color: #ef4444;
}
"""
        + (
            # #3051: hide the offline-only indicator unless the body is
            # marked offline — also before the client first sets the class,
            # so there is no flash. Scoped to the indicator so it works
            # without {% djust_offline_styles %}.
            """body:not(.djust-offline) .djust-offline-indicator[dj-offline-show] {
    display: none !important;
}
"""
            if show_when == "offline"
            else ""
        )
        + """</style>"""
    )

    return mark_safe(indicator_html + "\n" + indicator_css)


@register.simple_tag(takes_context=True)
def djust_offline_styles(context: Context) -> SafeString:
    """
    Include CSS styles for offline-related directives.

    Adds styles for:
    - .djust-online / .djust-offline body classes
    - dj-offline-show / dj-offline-hide / dj-offline-disable directives

    The emitted ``<style>`` carries ``request.csp_nonce`` when available
    (django-csp with ``CSP_INCLUDE_NONCE_IN``) so apps can drop
    ``'unsafe-inline'`` from their CSP ``style-src`` (see #655).

    Example:
        {% load djust_pwa %}
        <head>
            {% djust_offline_styles %}
        </head>
    """
    # #655: nonce the inline <style> so apps can drop 'unsafe-inline' from CSP.
    nonce_attr = _nonce_attr(context)
    styles = (
        (
            """<style%s>
/* Offline/Online body classes */"""
            % nonce_attr
        )
        + """
body.djust-offline [dj-offline-hide],
body:not(.djust-online) [dj-offline-hide] {
    display: none !important;
}

body.djust-online [dj-offline-show],
body:not(.djust-offline) [dj-offline-show] {
    display: none !important;
}

body.djust-offline [dj-offline-disable],
body:not(.djust-online) [dj-offline-disable] {
    pointer-events: none !important;
    opacity: 0.5 !important;
    cursor: not-allowed !important;
}

/* Offline indicator animations */
@keyframes djust-pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: 0.5; }
}

body.djust-offline .djust-indicator-dot {
    animation: djust-pulse 2s ease-in-out infinite;
}

/* Queued event indicator */
.djust-queued-indicator {
    position: fixed;
    bottom: 20px;
    right: 20px;
    background: #fef3c7;
    color: #92400e;
    padding: 12px 16px;
    border-radius: 8px;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
    font-size: 14px;
    z-index: 9999;
    display: none;
}

body.djust-offline .djust-queued-indicator.has-queued {
    display: block;
}

/* Syncing state */
.djust-syncing {
    position: relative;
}

.djust-syncing::after {
    content: '';
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    bottom: 0;
    background: rgba(255, 255, 255, 0.8);
    display: flex;
    align-items: center;
    justify-content: center;
}
</style>"""
    )
    return mark_safe(styles)


@register.inclusion_tag("djust/pwa_head.html", takes_context=True)
def djust_pwa_head(
    context: Context,
    name: str | None = None,
    theme_color: str | None = None,
) -> dict[str, Any]:
    """
    Include all PWA-related head tags at once.

    This is a convenience tag that includes:
    - PWA manifest
    - Service worker registration
    - Offline styles
    - Meta tags for mobile web app

    Args:
        name: App name
        theme_color: Theme color

    Example:
        {% load djust_pwa %}
        <head>
            {% djust_pwa_head name="My App" theme_color="#007bff" %}
        </head>
    """
    theme_color = _checked_color(theme_color, "theme_color")
    return {
        "name": name or get_djust_config().get("PWA_NAME", "djust App"),
        "theme_color": theme_color or get_djust_config().get("PWA_THEME_COLOR", "#007bff"),
        "static_url": getattr(settings, "STATIC_URL", "/static/"),
        # The request's CSP nonce for the inline <style> and <script>, as the other PWA tags
        # carry it (#655), so a strict CSP runs them (#4139). Escaped by the template.
        "csp_nonce": get_csp_nonce(context.get("request")) or "",
    }


@register.filter
def offline_fallback(value: Any, fallback: Any) -> Any:
    """
    Template filter to provide a fallback value for offline mode.

    In templates, you can use this to show placeholder content when
    dynamic data might not be available offline.

    Args:
        value: The primary value to display
        fallback: Fallback value to use if primary is empty/None

    Example:
        {{ user.name|offline_fallback:"Guest" }}
    """
    if value is None or value == "":
        return fallback
    return value
