
// ============================================================================
// Security Constants
// ============================================================================
// Dangerous keys that could cause prototype pollution attacks
export const UNSAFE_KEYS = ['__proto__', 'constructor', 'prototype'];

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
export function djustTabId() {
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
export function djustQueryParams(search: string) {
    const params: Params = {};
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
