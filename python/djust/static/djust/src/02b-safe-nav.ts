// ============================================================================
// Safe navigation target validation (security finding #16)
// ============================================================================
//
// Single shared scheme/origin guard applied at EVERY client-side navigation
// sink that assigns a server- or data-derived target to `window.location.href`
// (WS `navigate`, SSE `navigate`, and the live_patch/live_redirect cross-origin
// fallbacks). Both transports route through THIS function so the guard cannot
// drift apart again (#1646 — structural cure over N inline copies).
//
// Threat model: an attacker who influences a navigation target (a wire-protocol
// breach, a server bug, or a developer foot-gun such as
// `self.live_redirect(request.GET.get("next"))`) must not be able to pivot to
// open-redirect (CWE-601) or `javascript:` / `data:` DOM-XSS (CWE-79).
// Closes CodeQL js/client-side-unvalidated-url-redirection at every sink.
//
// Contract — `safeNavigationTarget(value)` returns a string SAFE to assign to
// `window.location.href`, or `null` if the target must be rejected:
//
//   - SAME-ORIGIN absolute path ("/foo", "/foo?x=1#h") → re-resolved against
//     window.location.origin and returned as pathname+search+hash. Accepted
//     ONLY if it genuinely resolves same-origin. Protocol-relative
//     ("//evil.com/x") and backslash/control-char tricks the WHATWG URL
//     parser normalizes off-origin ("/\evil.com", "/\t/evil",
//     "/\n//evil") are REJECTED.
//   - Absolute http:/https: URL ("https://sister.example/x") → returned
//     normalized via new URL(). This is the legitimate #1599 cross-origin
//     sister-site case.
//   - Everything else → null: javascript:/data:/vbscript:/blob:/file: schemes,
//     any opaque-origin result, unparseable / empty / non-string input.
//
// CSP-strict: pure function, no inline scripts, no DOM writes. Published via a
// `window.djust.*` member assignment so cross-module callers reach it by member
// access (minification- and cross-IIFE-lint safe).

import type { DjustInternalNamespace } from './types.ts';

(function () {
    window.djust = window.djust || ({} as DjustInternalNamespace & Record<string, unknown>);

    function safeNavigationTarget(value: unknown): string | null {
        // Reject empty / non-string up front.
        if (typeof value !== 'string' || value.length === 0) {
            if (globalThis.djustDebug) {
                console.warn('[djust] navigation target rejected (not a non-empty string): %o', value);
            }
            return null;
        }

        // Same-origin absolute path: must START with '/' (intent preserved
        // from the original — bare relatives like "dashboard" stay rejected).
        // A raw prefix check is NOT enough: the WHATWG URL parser normalizes
        // '\' → '/' and strips ASCII tab/newline, so "/\evil.com",
        // "/\/evil.com", "/\t/evil", "/\n//evil" all resolve CROSS-ORIGIN even
        // though charAt(1) !== '/'. Canonicalize the way the sink does
        // (#1825 — validate AFTER normalize): resolve against our own origin
        // and accept ONLY if the result is genuinely same-origin.
        if (value.charAt(0) === '/') {
            let resolved: URL;
            try {
                resolved = new URL(value, window.location.origin);
            } catch (_e) {
                if (globalThis.djustDebug) {
                    console.warn('[djust] navigation target rejected (unparseable path): %s', value);
                }
                return null;
            }
            if (resolved.origin === window.location.origin) {
                return resolved.pathname + resolved.search + resolved.hash;
            }
            // Resolved off-origin (e.g. "/\evil.com" → evil.com) → reject.
            if (globalThis.djustDebug) {
                console.warn('[djust] navigation target rejected (resolves cross-origin %s): %s', resolved.origin, value);
            }
            return null;
        }

        // Absolute URL: parse and allow only http:/https:. new URL() throws on
        // unparseable input; javascript:/data:/blob:/file:/vbscript: parse but
        // yield a disallowed protocol and/or an opaque ('null') origin.
        let url: URL;
        try {
            url = new URL(value);
        } catch (_e) {
            if (globalThis.djustDebug) {
                console.warn('[djust] navigation target rejected (unparseable): %s', value);
            }
            return null;
        }

        // Opaque-origin schemes (javascript:, data:, blob:, file: in many
        // engines) resolve to origin === 'null'. Reject defensively even if a
        // future engine widens the http/https allow-list above.
        if (url.origin === 'null') {
            if (globalThis.djustDebug) {
                console.warn('[djust] navigation target rejected (opaque origin): %s', value);
            }
            return null;
        }

        if (url.protocol === 'http:' || url.protocol === 'https:') {
            return url.toString();
        }

        if (globalThis.djustDebug) {
            console.warn('[djust] navigation target rejected (scheme %s): %s', url.protocol, value);
        }
        return null;
    }

    window.djust.safeNavigationTarget = safeNavigationTarget;

    // ------------------------------------------------------------------
    // Page-shell fallback (#3036)
    // ------------------------------------------------------------------
    //
    // A live navigation swaps only the dj-root, so the document around it (the
    // <head> stylesheets and scripts, scripts outside the root) stays the
    // PREVIOUS page's. The server renders the current page's shell fingerprint
    // into <meta name="djust-page-shell"> and sends the destination's on the
    // `mount` frame that answers a live_redirect_mount (dj-navigate,
    // live_redirect, back/forward). When the two differ the destination cannot
    // render correctly in place, so we reload: history.pushState (or the
    // popstate itself) already moved the address bar to the destination, so
    // reloading the current document IS a full load of the destination.
    //
    // It must be reload(), not location.replace(location.href): the URL is
    // already current, and replacing the document with a URL that differs from
    // the current one only by a fragment is a same-document FRAGMENT
    // navigation, not a load. With "/x/#sec" nothing would load and the reader
    // would see the old page under the new URL.
    //
    // No loop: only a live_redirect_mount reply carries `page_shell`, and the
    // load that follows mounts normally. No open redirect: reload() takes no
    // target, and nothing in the frame is read as one.

    function pageShellMismatch(frame: { type?: string; page_shell?: unknown } | null | undefined): boolean {
        if (!frame || typeof frame.page_shell !== 'string' || frame.page_shell === '') return false;
        const meta = document.querySelector('meta[name="djust-page-shell"]');
        const current = meta ? meta.getAttribute('content') : null;
        // A page without a fingerprint (not rendered by djust, or no <head>)
        // keeps the in-place swap, exactly as before.
        if (!current) return false;
        return current !== frame.page_shell;
    }

    // The one place a shell mismatch leaves the page; a seam so jsdom tests can
    // observe it (jsdom cannot navigate).
    window.djust._fullPageLoad = function () {
        window.location.reload();
    };

    /**
     * Returns true (and starts a full page load) when ``frame`` is a mount
     * reply whose page shell differs from the document's. The caller must
     * then drop the frame instead of applying it.
     */
    function fallBackToFullLoadOnShellChange(
        frame: { type?: string; page_shell?: unknown } | null | undefined,
    ): boolean {
        if (!frame || frame.type !== 'mount' || !pageShellMismatch(frame)) return false;
        if (globalThis.djustDebug) {
            console.log('[djust] page shell differs from the destination, full page load');
        }
        window.djust._fullPageLoad();
        return true;
    }

    window.djust.fallBackToFullLoadOnShellChange = fallBackToFullLoadOnShellChange;
})();
