import { djustQueryParams } from './00b-core-constants.ts';
import {
    pendingTurboReinit,
    reinitLiveViewForTurboNav,
    setPendingTurboReinit,
    setTurboSwapping,
} from './01-dom-helpers-turbo.ts';
import { LiveViewWebSocket, findPageViewContainer, setLiveViewWS } from './03-websocket.ts';
import { bindLiveViewEvents } from './09-event-binding.ts';
import { globalLoadingManager } from './10-loading-states.ts';
import { _installPageParameterContracts } from './11-event-handler.ts';
import { _djustWithChunks } from './13c-chunk-loader.ts';
import { mountHooks } from './19-hooks.ts';
import { bindModelElements } from './20-model-binding.ts';


// ============================================================================
// SSE Transport Fallback
// ============================================================================

/**
 * Switch the active transport to SSE.
 *
 * Called either when WebSocket exhausts all reconnect attempts (automatic
 * fallback) or directly when WebSocket is disabled and SSE is available.
 * Replaces the global liveViewWS instance with a LiveViewSSE instance and
 * mounts the view via the SSE stream endpoint.
 */
export function _switchToSSETransport() {
    // #2632: page container only — the WS autoMount twin of this lookup.
    const container = findPageViewContainer();
    if (!container) {
        console.warn('[SSE] No [dj-view] container found, cannot switch to SSE transport');
        return;
    }
    const viewPath = container.getAttribute('dj-view');
    if (!viewPath) {
        console.warn('[SSE] [dj-view] has no view path attribute, cannot switch to SSE transport');
        return;
    }

    if (globalThis.djustDebug) console.log('[SSE] Switching to SSE transport for view:', viewPath);

    const sseInstance = new window.djust.LiveViewSSE();
    setLiveViewWS(sseInstance);
    window.djust.liveViewInstance = sseInstance;

    const urlParams = djustQueryParams(window.location.search);
    sseInstance.connect(viewPath, urlParams);
}

// Expose for tests and manual override
window.djust._switchToSSETransport = _switchToSSETransport;

// ============================================================================
// Auto-stamp dj-root and dj-liveview-root on [dj-view]
// elements so developers only need to write dj-view (#258).
// Extracted as a helper so both djustInit() and reinitLiveViewForTurboNav() can call it.
// #3302: `dj-view` / `dj-root` on `<html>` or `<head>` is unsupported. It is
// ignored everywhere the client looks for a container, so the page stays a
// plain HTTP page instead of mounting a view that replaces the whole document
// element. Say so once.
let _documentRootWarned = false;
function warnUnsupportedDocumentRoot() {
    if (_documentRootWarned) return;
    for (const el of [document.documentElement, document.head]) {
        if (el && (el.hasAttribute('dj-view') || el.hasAttribute('dj-root'))) {
            _documentRootWarned = true;
            console.warn(
                '[djust] dj-view / dj-root on <' + el.tagName.toLowerCase() + '> is not supported and is ignored: ' +
                'no live view is mounted and the page stays a plain HTTP page. ' +
                'Put dj-view on <body> or a <div> (system check djust.T025).'
            );
            return;
        }
    }
}

export function autoStampRootAttributes() {
    warnUnsupportedDocumentRoot();
    const allContainers = document.querySelectorAll('[dj-view]:not(html):not(head)');
    allContainers.forEach(container => {
        if (!container.hasAttribute('dj-root')) {
            container.setAttribute('dj-root', '');
        }
        if (!container.hasAttribute('dj-liveview-root')) {
            container.setAttribute('dj-liveview-root', '');
        }
    });
    return allContainers;
}

window.djust._autoStampRootAttributes = autoStampRootAttributes;

// #4236: a page whose root is marked data-djust-transport="http" (a @live_view
// function view: no class a socket can mount) uses the HTTP fallback directly.
function _pageUsesHttpTransport(containers: NodeListOf<Element> | Element[]) {
    for (const container of containers) {
        if (container.getAttribute('data-djust-transport') === 'http') return true;
    }
    return false;
}

// HTTP-only mode: a disabled WS instance, so sendEvent() falls through to HTTP.
// ``httpOnly`` marks the transport as chosen (no refused mount behind it).
export function _startHttpOnlyTransport() {
    const transport = new LiveViewWebSocket();
    setLiveViewWS(transport);
    transport.enabled = false;
    transport.httpOnly = true;
    window.djust.liveViewInstance = transport;
}

// Start the page's transport for its eager containers; false when there are none.
// Shared by the first load and a TurboNav load (#4236).
export function _startPageTransport(eagerContainers: NodeListOf<Element> | Element[]) {
    if (eagerContainers.length === 0) return false;
    const wsEnabled = window.DJUST_USE_WEBSOCKET !== false;
    const sseAvailable = typeof window.djust.LiveViewSSE !== 'undefined' && typeof EventSource !== 'undefined';
    if (_pageUsesHttpTransport(eagerContainers)) {
        if (globalThis.djustDebug) console.log('[LiveView] HTTP transport (data-djust-transport="http")');
        _startHttpOnlyTransport();
    } else if (wsEnabled) {
        const transport = new LiveViewWebSocket();
        setLiveViewWS(transport);
        window.djust.liveViewInstance = transport;
        // Wire SSE fallback: if WebSocket exhausts all reconnect attempts AND
        // the SSE transport is available, switch over automatically.
        if (sseAvailable) {
            transport.onTransportFailed = () => _switchToSSETransport();
        }
        transport.connect();
        transport.startHeartbeat();
    } else if (sseAvailable) {
        // use_websocket: false but SSE is available — skip WebSocket entirely
        if (globalThis.djustDebug) console.log('[LiveView] WebSocket disabled, using SSE transport directly');
        _switchToSSETransport();
    } else {
        if (globalThis.djustDebug) console.log('[LiveView] HTTP-only mode (use_websocket: false)');
        _startHttpOnlyTransport();
    }
    return true;
}

// Initialize on load (support both normal page load and dynamic script injection via TurboNav)
// #4007: under the core bundle the page's client chunks load first, so a page
// that uses one binds and connects exactly as with the single bundle. With no
// chunk needed (and always under the full bundle) init runs synchronously.
function djustInit() {
    _djustWithChunks(document, _djustInitNow);
}

function _djustInitNow() {
    if (globalThis.djustDebug) console.log('[LiveView] Initializing...');

    // Initialize lazy hydration manager
    window.djust.lazyHydration?.init();

    // Auto-stamp root attributes on all [dj-view] elements
    const allContainers = autoStampRootAttributes();
    _installPageParameterContracts();

    if (allContainers.length === 0) {
        // (A root on <html>/<head> already got its own, precise warning.)
        if (globalThis.djustDebug && !_documentRootWarned) console.error(
            '[LiveView] No containers found! Your template root element needs:\n' +
            '  dj-view="app.views.MyView"\n' +
            'Example: <div dj-view="myapp.views.DashboardView">'
        );
    } else {
        if (globalThis.djustDebug) console.log(`[LiveView] Found ${allContainers.length} containers`);
    }

    const lazyContainers = document.querySelectorAll('[dj-view][dj-lazy]:not(html):not(head)');
    const eagerContainers = document.querySelectorAll('[dj-view]:not([dj-lazy]):not(html):not(head)');

    // Register lazy containers with the lazy hydration manager
    lazyContainers.forEach(container => {
        window.djust.lazyHydration?.register(container);
    });

    if (!_startPageTransport(eagerContainers) && lazyContainers.length > 0) {
        if (globalThis.djustDebug) console.log('[LiveView] Deferring WebSocket connection until lazy elements are needed');
    }

    window.djust._localBindings?.sync();

    // Bind initial events
    bindLiveViewEvents();

    // Extract colocated hook definitions from <script type="djust/hook"> tags
    // emitted by the {% colocated_hook %} template tag.  Must run BEFORE
    // mountHooks() so newly registered definitions are visible to the scan.
    if (window.djust.extractColocatedHooks) {
        window.djust.extractColocatedHooks(document);
    }

    // Mount dj-hook elements. A hook a later script registers is retried once
    // the document's deferred scripts have run, not warned about now (#3992).
    mountHooks(document, { deferMissing: true });

    // Bind dj-model elements
    bindModelElements();

    // Initialize Draft Mode
    window.djust._drafts?.init();

    // Scan and register dj-loading attributes
    globalLoadingManager.scanAndRegister();

    // Initialize virtual lists and infinite-scroll viewport observers (v0.5.0)
    if (window.djust.initVirtualLists) window.djust.initVirtualLists(document);
    if (window.djust.initInfiniteScroll) window.djust.initInfiniteScroll(document);

    // Mark as initialized so turbo:load handler knows we're ready
    window.djustInitialized = true;
    if (globalThis.djustDebug) console.log('[LiveView] Initialization complete, window.djustInitialized = true');

    // Check if we have a pending turbo reinit (turbo:load fired before we finished init)
    if (pendingTurboReinit) {
        if (globalThis.djustDebug) console.log('[LiveView] Processing pending turbo:load reinit');
        setPendingTurboReinit(false);
        setTurboSwapping(true);
        _djustWithChunks(document, function () {
            setTurboSwapping(false);
            reinitLiveViewForTurboNav();
        });
    }
}

if (document.readyState === 'loading') {
    // Deferred to DOMContentLoaded, by which point the whole bundle has run.
    document.addEventListener('DOMContentLoaded', djustInit);
} else {
    // #2185: do NOT call djustInit() synchronously here. This file is module
    // 14 of 55 and the bundle is a single concatenated IIFE, so at this point
    // every LATER module is still unexecuted and has not yet published its
    // `window.djust.*` API. djustInit() calls three of them through existence
    // guards:
    //
    //     if (window.djust.extractColocatedHooks) ...   -> 32-colocated-hooks.ts
    //     if (window.djust.initVirtualLists) ...        -> 29-virtual-list.ts
    //     if (window.djust.initInfiniteScroll) ...      -> 30-infinite-scroll.ts
    //
    // Those guards make the skip SILENT: dj-virtual never virtualizes,
    // infinite-scroll observers never attach, colocated hooks never register —
    // with no error, and no self-heal until some later patch happens to run
    // reinitAfterDOMUpdate().
    //
    // It is intermittent because it depends on `readyState` at this instant:
    // a cold parse during HTML streaming is 'loading' (safe branch), while a
    // warm/cached load is already 'interactive' and takes this one. Measured
    // on a failing load: readyState "interactive",
    // typeof window.djust.initVirtualLists === "undefined".
    //
    // A microtask is sufficient and is the smallest correct delay: the rest of
    // the bundle is synchronous, so it is guaranteed to finish before any
    // microtask drains — no frame is lost and nothing paints in between.
    //
    // `queueMicrotask`, NOT `Promise.resolve().then(djustInit)`. The promise
    // form turns any exception thrown during init into a silent unhandled
    // rejection; queueMicrotask lets it surface as a normal uncaught error.
    // That matters here specifically: the #1370 TDZ crash was a throw from
    // inside djustInit, and tests/js/bundle-init-no-tdz.test.js exists to
    // catch that class. Swallowing it would disarm that guard.
    queueMicrotask(djustInit);
}
