// djust - WebSocket + HTTP Fallback Client

// ============================================================================
// Global Namespace
// ============================================================================

// Create djust namespace at the top to ensure it's available for all exports
window.djust = window.djust || {};

// ============================================================================
// API prefix resolution (#987) — FORCE_SCRIPT_NAME / sub-path mount support
// ============================================================================
// Resolves window.djust.apiPrefix once at bootstrap. Priority:
//   1. Explicit global (set BEFORE client.js loads) — highest.
//   2. <meta name="djust-api-prefix" content="..."> emitted by the
//      {% djust_client_config %} template tag.
//   3. Compile-time default '/djust/api/'.
//
// Companion helper: djust.apiUrl(path) joins prefix + path with slash
// normalization. Used by 48-server-functions.js (djust.call) and will
// be the canonical API URL builder for future client modules.
(function initApiPrefix() {
    // 1. Explicit override wins — developer set it manually before the
    //    bundle loaded (rare, but it's how integrators inject custom
    //    behaviour without patching client.js).
    //
    //    Backward-compat note: an explicit empty string ('') is treated
    //    as "use default" because the meta-tag fallback below also uses
    //    `prefix || '/djust/api/'`. Integrators who want to genuinely
    //    disable the prefix should set a non-empty sentinel like '/'.
    if (typeof window.djust.apiPrefix !== 'undefined' && window.djust.apiPrefix !== null) {
        return;
    }
    // 2. Meta tag emitted by {% djust_client_config %}. reverse()-derived
    //    so it honors FORCE_SCRIPT_NAME and api_patterns(prefix=...).
    let prefix = '';
    try {
        const meta = document.querySelector('meta[name="djust-api-prefix"]');
        if (meta) {
            const raw = meta.getAttribute('content');
            if (raw) prefix = raw.trim();
        }
    } catch (_) { /* SSR / detached DOM — fall through to default */ }
    // 3. Compile-time default.
    window.djust.apiPrefix = prefix || '/djust/api/';
})();

// Helper: join the configured API prefix with a relative path, normalizing
// slashes so '/prefix/' + '/path' doesn't produce '/prefix//path'. Callers
// pass the portion AFTER the prefix; this helper guarantees exactly one
// slash at the junction regardless of whether either side carries one.
//
// Absolute-URL note: this helper does NOT special-case absolute URLs. A
// call like apiUrl('https://evil.com/') would return
// '/djust/api/https://evil.com/' — the concatenation is naive by design.
// All current callers pass relative paths built from encodeURIComponent()
// segments (see 48-server-functions.js), so an attacker-controlled
// absolute URL cannot reach this helper. If a future caller derives
// `path` from user input, it MUST validate or encode it first.
window.djust.apiUrl = function apiUrl(path) {
    const raw = window.djust.apiPrefix || '/djust/api/';
    const normalizedPrefix = raw.endsWith('/') ? raw : raw + '/';
    const p = path == null ? '' : String(path);
    const normalizedPath = p.startsWith('/') ? p.slice(1) : p;
    return normalizedPrefix + normalizedPath;
};

// ============================================================================
// SSE prefix resolution (#992) — same pattern as apiPrefix, different meta tag
// ============================================================================
// Resolves window.djust.ssePrefix once at bootstrap. Priority matches
// apiPrefix: explicit global > <meta name="djust-sse-prefix"> > '/djust/'.
// Used by 03b-sse.js for EventSource + event POST URL construction.
(function initSsePrefix() {
    if (typeof window.djust.ssePrefix !== 'undefined' && window.djust.ssePrefix !== null) {
        return;
    }
    let prefix = '';
    try {
        const meta = document.querySelector('meta[name="djust-sse-prefix"]');
        if (meta) {
            const raw = meta.getAttribute('content');
            if (raw) prefix = raw.trim();
        }
    } catch (_) { /* SSR / detached DOM — fall through to default */ }
    window.djust.ssePrefix = prefix || '/djust/';
})();

// Mirror of apiUrl() for the SSE prefix. Same slash-normalization rules,
// same absolute-URL caveat (callers must encode/validate user input).
window.djust.sseUrl = function sseUrl(path) {
    const raw = window.djust.ssePrefix || '/djust/';
    const normalizedPrefix = raw.endsWith('/') ? raw : raw + '/';
    const p = path == null ? '' : String(path);
    const normalizedPath = p.startsWith('/') ? p.slice(1) : p;
    return normalizedPrefix + normalizedPath;
};

// ============================================================================
// WebSocket path resolution (#3186) — same pattern as ssePrefix
// ============================================================================
// Resolves window.djust.wsPath once at bootstrap. Priority: explicit global >
// <meta name="djust-ws-path"> (emitted by {% djust_client_config %} from the
// script prefix, so it honors FORCE_SCRIPT_NAME / SCRIPT_NAME) > '/ws/live/'.
// Used by 03-websocket.js connect() to build the socket URL.
(function initWsPath() {
    if (typeof window.djust.wsPath !== 'undefined' && window.djust.wsPath !== null) {
        return;
    }
    let path = '';
    try {
        const meta = document.querySelector('meta[name="djust-ws-path"]');
        if (meta) {
            const raw = meta.getAttribute('content');
            if (raw) path = raw.trim();
        }
    } catch (_) { /* SSR / detached DOM — fall through to default */ }
    window.djust.wsPath = path || '/ws/live/';
})();

// Build the same-host WebSocket URL for the resolved path. Only a
// root-relative path is honored: anything else (an absolute URL, a
// protocol-relative '//host' value) falls back to '/ws/live/' so the socket
// always targets the page's own host.
window.djust.wsUrl = function wsUrl() {
    let path = window.djust.wsPath || '/ws/live/';
    if (typeof path !== 'string' || !path.startsWith('/') || path.startsWith('//')) {
        if (!window.djust._wsPathWarned) {
            window.djust._wsPathWarned = true;
            console.warn(
                '[LiveView] Ignoring djust.wsPath %s: it must be a path starting with a single "/" '
                + '(check DJUST_WS_PATH); using /ws/live/.',
                String(path)
            );
        }
        path = '/ws/live/';
    }
    if (!path.endsWith('/')) path = path + '/';
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${protocol}//${window.location.host}${path}`;
};

// ============================================================================
// Wire-protocol version (#3658)
// ============================================================================
// The shape of the frames this bundle reads and writes. It must equal
// PROTOCOL_VERSION in python/djust/_protocol.py (a test compares the two). The
// client sends it with every mount verb and fallback POST, and reloads the page
// when the server names another (02c-frame-dispatch.js `protocolMismatch`).
window.djust.PROTOCOL = 2;

// ============================================================================
// djLog: debug-gated console.log (#761)
// ============================================================================
// Per djust/CLAUDE.md: "No console.log in JS without if (globalThis.djustDebug)
// guard". Rather than sprinkle that conditional at every callsite, client.js
// uses djLog which checks the flag once per call. Tree-shakes nothing (we
// still evaluate the args in the call), but at least the console stays clean
// when djustDebug is false.
//
// console.warn / console.error are NOT guarded — those indicate real problems
// and should be visible in prod.
//
// A page may wrap console.log (a test harness that joins its arguments, say).
// Strict event params are null-prototype objects, which `args.join(' ')`
// cannot stringify, so such a wrapper throws. Diagnostics must never abort the
// code path being logged, so a throwing console is swallowed here.
const djLog = (window.djLog = function djLog(...args) {
    if (!globalThis.djustDebug) return;
    try {
        console.log(...args);
    } catch (_) {
        /* a page-installed console.log hook threw; logging is best-effort */
    }
});

// ============================================================================
// CSRF token for HTTP requests (event fallback, djust.call)
// ============================================================================
// Order: a rendered {% csrf_token %} input, then the CSRF cookie under the
// project's configured name, then the token the server emits in
// <meta name="djust-csrf-token">. The cookie is preferred over the meta tag
// because Django rotates the token at login and the cookie follows the
// rotation; the meta tag covers CSRF_COOKIE_HTTPONLY and CSRF_USE_SESSIONS,
// where the cookie is not readable from JavaScript. Empty values are skipped
// (the Rust engine renders "" for a csrf_token with no request, #696).
window.djust.csrfToken = function csrfToken() {
    try {
        const input = document.querySelector('[name=csrfmiddlewaretoken]');
        if (input && input.value) return input.value;
        const nameMeta = document.querySelector('meta[name="djust-csrf-cookie"]');
        const cookieName = (nameMeta && nameMeta.getAttribute('content')) || 'csrftoken';
        for (const part of (document.cookie || '').split(';')) {
            const eq = part.indexOf('=');
            if (eq > -1 && part.slice(0, eq).trim() === cookieName) {
                const value = decodeURIComponent(part.slice(eq + 1).trim());
                if (value) return value;
            }
        }
        const tokenMeta = document.querySelector('meta[name="djust-csrf-token"]');
        return (tokenMeta && tokenMeta.getAttribute('content')) || '';
    } catch (_) {
        return '';
    }
};

// ============================================================================
// Double-Load Guard
// ============================================================================
// Prevent double execution when client.js is included in both base template
// (for TurboNav compatibility) and injected by LiveView.
if (window._djustClientLoaded) {
    if (globalThis.djustDebug) console.log('[LiveView] client.js already loaded, skipping duplicate initialization');
} else {
window._djustClientLoaded = true;

// ============================================================================
// Security Constants
// ============================================================================
// Dangerous keys that could cause prototype pollution attacks
const UNSAFE_KEYS = ['__proto__', 'constructor', 'prototype'];

// ============================================================================
// dj-cloak CSS injection — hide [dj-cloak] elements until mount completes
// ============================================================================
(function() {
    const style = document.createElement('style');
    style.textContent = '[dj-cloak] { display: none !important; }';
    document.head.appendChild(style);
})();

// ============================================================================
// The page's tab id (#4106)
// ============================================================================
// The page GET puts <meta name="djust-tab" content="..."> in the document. The
// client sends it back on the socket and SSE mount frames and on every
// fallback POST, and the server keeps one saved state per tab under it. An
// empty string when the page carries none: the server then saves nothing.
function djustTabId() {
    // The LAST one: a navigation that merges a new page's <head> into the
    // document may leave the previous page's tag in front of the new one.
    // Inside <head> only: a <meta> in the body is page content, not the id.
    const metas = document.head ? document.head.querySelectorAll('meta[name="djust-tab"]') : [];
    const meta = metas[metas.length - 1];
    return (meta && meta.getAttribute('content')) || '';
}

// ============================================================================
// A query string as handle_params() receives it (#4125)
// ============================================================================
// A key given once is its value; a key given more than once is the list of
// its values, in order. That is what the page GET and the fallback POST hand
// handle_params() (``_http_url_params``), so every mount, live_redirect and
// url_change frame sends this shape. `Object.fromEntries` kept only the last
// value of a repeated key.
function djustQueryParams(search) {
    const params = {};
    for (const [key, value] of new URLSearchParams(search)) {
        if (!Object.prototype.hasOwnProperty.call(params, key)) {
            params[key] = value; // eslint-disable-line security/detect-object-injection
        } else if (Array.isArray(params[key])) { // eslint-disable-line security/detect-object-injection
            params[key].push(value); // eslint-disable-line security/detect-object-injection
        } else {
            params[key] = [params[key], value]; // eslint-disable-line security/detect-object-injection
        }
    }
    return params;
}
