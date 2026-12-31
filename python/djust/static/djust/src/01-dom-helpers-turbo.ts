
// ============================================================================
// DOM Helper Functions
// ============================================================================

/**
 * Find the closest parent component ID by walking up the DOM tree.
 * Used by event handlers to determine which component an event originated from.
 * @param {HTMLElement} element - Starting element
 * @returns {string|null} - Component ID or null if not found
 */
function getComponentId(element: HTMLElement): string|null {
    let currentElement: HTMLElement | null = element;
    while (currentElement && currentElement !== document.body) {
        if (currentElement.dataset.componentId) {
            return currentElement.dataset.componentId;
        }
        currentElement = currentElement.parentElement;
    }
    return null;
}

/**
 * Find the closest parent embedded view ID by walking up the DOM tree.
 * Used by event handlers to route events to embedded child views.
 * @param {HTMLElement} element - Starting element
 * @returns {string|null} - Embedded view ID or null if not found
 */
function getEmbeddedViewId(element: HTMLElement): string|null {
    let currentElement: HTMLElement | null = element;
    while (currentElement && currentElement !== document.body) {
        if (currentElement.dataset.djustEmbedded) {
            return currentElement.dataset.djustEmbedded;
        }
        currentElement = currentElement.parentElement;
    }
    return null;
}

// ============================================================================
// TurboNav Integration - Early Registration
// ============================================================================
// Register turbo:load handler early to ensure it's ready before TurboNav navigation.
// This handler will be called when TurboNav swaps page content.

// Track if we've been initialized via DOMContentLoaded
// Exposed on window for external detection (e.g., Playwright E2E tests)
window.djustInitialized = false;

// Track pending turbo:load reinit
let pendingTurboReinit = false;
let _djustTurboSwapping = false;

window.addEventListener('turbo:load', function(_event) {
    if (globalThis.djustDebug) console.log('[LiveView:TurboNav] turbo:load event received!');
    if (globalThis.djustDebug) console.log('[LiveView:TurboNav] djustInitialized:', window.djustInitialized);

    if (!window.djustInitialized) {
        // client.js hasn't finished initializing yet, defer reinit
        if (globalThis.djustDebug) console.log('[LiveView:TurboNav] Deferring reinit until DOMContentLoaded completes');
        pendingTurboReinit = true;
        return;
    }

    // #4007: the new page's client chunks load before it is bound.
    _djustTurboSwapping = true;
    _djustWithChunks(document, function () {
        _djustTurboSwapping = false;
        try {
            reinitLiveViewForTurboNav();
        } catch (error) {
            console.error('[LiveView:TurboNav] Error during reinit:', error);
        }
    });
});

// Reinitialize LiveView after TurboNav navigation
function reinitLiveViewForTurboNav() {
    if (globalThis.djustDebug) console.log('[LiveView:TurboNav] Reinitializing LiveView...');

    // Forget the old page's dj-window-* / dj-document-* elements; re-binding
    // below registers the new page's. The listeners themselves stay: window
    // and document survive the swap, so installing them again would send every
    // event once more per navigation.
    if (typeof _scopedRegistry !== 'undefined') {
        _scopedRegistry.clear();
    }

    // Disconnect existing WebSocket
    if (liveViewWS) {
        if (globalThis.djustDebug) console.log('[LiveView:TurboNav] Disconnecting existing WebSocket');
        liveViewWS.disconnect();
        liveViewWS = null;
    }

    // Reset client VDOM version
    clientVdomVersion = null;
    // The views hydrated beside the old page view went with it (#3252).
    clearSlots();

    // Clear lazy hydration state
    window.djust.lazyHydration?.init();

    // Auto-stamp root attributes on new content before querying containers
    autoStampRootAttributes();
    globalThis.djust._installPageParameterContracts();

    // Find all LiveView containers in the new content
    const allContainers = document.querySelectorAll('[dj-view]:not(html):not(head)');
    const lazyContainers = document.querySelectorAll('[dj-view][dj-lazy]:not(html):not(head)');
    const eagerContainers = document.querySelectorAll('[dj-view]:not([dj-lazy]):not(html):not(head)');

    if (globalThis.djustDebug) console.log(`[LiveView:TurboNav] Found ${allContainers.length} containers (${lazyContainers.length} lazy, ${eagerContainers.length} eager)`);

    // Register lazy containers with the lazy hydration manager
    lazyContainers.forEach(container => {
        window.djust.lazyHydration?.register(container);
    });

    // The page's transport, chosen as on the first load: the HTTP marker
    // (#4236), use_websocket: false, SSE, or a WebSocket.
    if (_startPageTransport(eagerContainers)) {
        if (globalThis.djustDebug) console.log('[LiveView:TurboNav] Started the page transport');
    } else if (lazyContainers.length > 0) {
        if (globalThis.djustDebug) console.log('[LiveView:TurboNav] Deferring WebSocket connection until lazy elements are needed');
    } else {
        if (globalThis.djustDebug) console.log('[LiveView:TurboNav] No LiveView containers found, skipping WebSocket');
    }

    // Stop every poll before re-binding — including the ones on elements the
    // swap already detached, which a document query cannot see.
    teardownPollsIn(document);
    _sweepOrphanedPolls();

    // Clean up scoped (window/document) listeners before re-binding
    for (const el of _scopedListenerElements) {
        _cleanupScopedListeners(el as HTMLElement);
    }

    // Re-bind events and hooks
    reinitAfterDOMUpdate();

    // Re-scan dj-loading attributes
    globalLoadingManager.scanAndRegister();

    if (globalThis.djustDebug) console.log('[LiveView:TurboNav] Reinitialization complete');
}
