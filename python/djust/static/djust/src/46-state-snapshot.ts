
// ============================================================================
// State Snapshot — client half (v0.6.0)
// ============================================================================
//
// Captures the current view's public state on before-navigate and posts it to
// the Service Worker's state cache. On popstate (back-button), looks up a
// cached state and stashes it on window.djust._pendingStateSnapshot so the
// next outbound live_redirect_mount can include it.
//
// The server grants persistence: declared persist="client", client=True
// fields. The client echoes signed tokens, never infers grants.
//
// Non-invasive: this module only wires listeners and reads/writes one
// globalThis slot. It never mutates the DOM or WebSocket directly.


import { findPageViewContainer } from './03-websocket.ts';
(function () {
    globalThis.djust = globalThis.djust || {};

    function _swBridge() {
        return globalThis.djust && globalThis.djust._sw;
    }

    function _currentViewSlug(fromUrl: string) {
        // The route map has pathname -> view-slug entries. When a caller
        // passes ``fromUrl`` (the source URL captured at dispatch time —
        // see Fix #9), prefer that over ``location.pathname`` since
        // pushState() in 18-navigation.ts runs BEFORE the
        // ``djust:before-navigate`` dispatch, leaving
        // ``location.pathname`` already pointing at the DESTINATION.
        // #2949 / ADR-038 E3-8: ``fromUrl`` is a cache key (pathname + query);
        // the route map is keyed by pathname alone.
        const pathname = String(fromUrl
            || ((typeof window !== 'undefined' && window.location)
                ? window.location.pathname
                : '/')).split('?')[0].split('#')[0];
        const routeMap = (globalThis.djust && globalThis.djust._routeMap) || {};
        // `pathname` is derived from user-controllable URL state — walk
        // own entries via Object.entries instead of indexing with the
        // user-controllable key, which is prototype-pollution-immune by
        // construction. Closes #1361.
        for (const [routePath, viewPath] of Object.entries(routeMap)) {
            if (routePath === pathname) return viewPath;
        }
        if (typeof document !== 'undefined') {
            const container = findPageViewContainer(); // #2632: never a sticky root's ""
            if (container) return container.getAttribute('dj-view') || '';
        }
        return '';
    }

    function _serializeCurrentState(slug: string) {
        // Finding #4 (CWE-345 → CWE-915): the canonical record on
        // `window.djust._clientState[slug]` is now the OPAQUE
        // server-signed snapshot blob (`state_snapshot_signed`), populated
        // by WebSocket/SSE mount and authorized event responses. We echo
        // that blob back VERBATIM — never JSON.stringify it. Re-serializing
        // would discard the server's HMAC signature, and the restore path
        // would (correctly) reject the unsigned payload. The blob is a
        // string by construction; anything else is treated as "no snapshot".
        if (!slug) return null;
        const bag = (globalThis.djust && globalThis.djust._clientState) || {};
        // eslint-disable-next-line security/detect-object-injection
        const signed = bag[slug];
        if (typeof signed !== 'string' || !signed) return null;
        return signed;
    }

    function _captureBeforeNavigate(event: CustomEvent) {
        const bridge = _swBridge();
        if (!bridge || typeof bridge.captureState !== 'function') return;
        // Fix #9: prefer the explicit ``fromUrl`` in the CustomEvent
        // detail so we capture under the SOURCE URL, not the post-
        // pushState destination.
        // #2949 / ADR-038 E3-8: the capture key is pathname + query.
        const fromUrl = (event && event.detail && event.detail.fromUrl)
            || ((typeof window !== 'undefined' && window.location)
                ? window.location.pathname + window.location.search
                : '/');
        const slug = _currentViewSlug(fromUrl);
        if (!slug) return;
        const json = _serializeCurrentState(slug as string);
        try {
            if (json) {
                bridge.captureState(fromUrl, slug, json);
            } else if (typeof bridge.forgetState === 'function') {
                // Skipping capture would leave a previously cached token alive.
                bridge.forgetState(fromUrl);
            }
        } catch (e) {
            if (globalThis.djustDebug) {
                console.warn('[state-snapshot] captureState threw', e);
            }
        }
    }

    // Fix #2: kept for backwards-compat — prewarm the pending slot via
    // an async lookup. Does NOT gate popstate send (the popstate handler
    // in 18-navigation.ts now awaits ``lookupStateForUrl`` directly).
    function _popstateLookup(_popstateEvent: Event) {
        const bridge = _swBridge();
        if (!bridge || typeof bridge.lookupState !== 'function') return;
        const url = (typeof window !== 'undefined' && window.location)
            ? window.location.pathname + window.location.search
            : '/';
        bridge.lookupState(url).then(function (reply: any) {
            if (!reply || !reply.hit) {
                globalThis.djust._pendingStateSnapshot = null;
                return;
            }
            globalThis.djust._pendingStateSnapshot = {
                view_slug: reply.view_slug,
                state_json: reply.state_json,
                ts: reply.ts,
            };
            if (globalThis.djustDebug) {
                console.log('[state-snapshot] restored pending snapshot for', url);
            }
        }).catch(function () {
            globalThis.djust._pendingStateSnapshot = null;
        });
    }

    // Public awaitable used by 18-navigation.ts popstate handler (Fix
    // #2). Resolves to ``{view_slug, state_json, ts}`` on hit, or
    // ``null`` on miss / unavailable bridge. Does NOT mutate
    // ``_pendingStateSnapshot`` — the caller owns that slot.
    function lookupStateForUrl(url: string) {
        const bridge = _swBridge();
        if (!bridge || typeof bridge.lookupState !== 'function') {
            return Promise.resolve(null);
        }
        return bridge.lookupState(url).then(function (reply: any) {
            if (!reply || !reply.hit) return null;
            return {
                view_slug: reply.view_slug,
                state_json: reply.state_json,
                ts: reply.ts,
            };
        }).catch(function () { return null; });
    }

    if (typeof window !== 'undefined') {
        // before-navigate — fired by 18-navigation.ts on live_redirect /
        // dj-navigate / popstate-cross-view. Capture BEFORE the WS frame
        // goes out so the cache entry for the CURRENT URL is fresh.
        window.addEventListener('djust:before-navigate', _captureBeforeNavigate as EventListener);
        // popstate — lookup the cached snapshot for the destination URL
        // so 18-navigation.ts can attach it to the outbound
        // live_redirect_mount frame.
        window.addEventListener('popstate', _popstateLookup);
    }

    globalThis.djust._stateSnapshot = {
        _capture: _captureBeforeNavigate,
        _lookupOnPopstate: _popstateLookup,
        _serialize: _serializeCurrentState,
        lookupStateForUrl: lookupStateForUrl,
    };
})();
