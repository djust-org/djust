import { djustQueryParams } from './00b-core-constants.ts';
import { isWSConnected } from './02-response-handler.ts';
import { LiveViewWebSocket, findPageViewContainer, liveViewWS, setLiveViewWS } from './03-websocket.ts';
import { _scanSet, reinitAfterDOMUpdate } from './09-event-binding.ts';
import { handleEvent } from './11-event-handler.ts';
import { installSlotListeners, registerSlot } from './13b-view-slots.ts';
import { _startHttpOnlyTransport } from './14-init.ts';


// ============================================================================
// Lazy Hydration Support (Performance Optimization)
// ============================================================================

/**
 * Lazy LiveView Hydration Manager
 *
 * Defers WebSocket connection and LiveView mounting until elements enter the
 * viewport. This significantly reduces memory usage and WebSocket connections
 * for pages with below-fold LiveView components.
 *
 * Usage:
 *   <div dj-view="my_view" dj-lazy>
 *     <!-- Content loads when element scrolls into view -->
 *   </div>
 *
 *   <div dj-view="my_view" dj-lazy="click">
 *     <!-- Content loads on first user interaction -->
 *   </div>
 *
 * Supported lazy modes:
 *   - "viewport" (default): Mount when element enters viewport
 *   - "click": Mount on first click within the element
 *   - "hover": Mount on first mouse hover
 *   - "idle": Mount when browser is idle (requestIdleCallback)
 */
const lazyHydrationManager = {
    // Set of element IDs that have been hydrated
    hydratedElements: new Set(),

    // IntersectionObserver instance for viewport-based hydration
    viewportObserver: null as IntersectionObserver | null,

    // The container each address was hydrated into. An address is free again
    // once its container has left the page.
    containers: new Map(),

    // Containers already registered or hydrated (see adopt()).
    known: new WeakSet(),

    // Queue of elements waiting for WebSocket connection
    pendingMounts: [] as { element: HTMLElement; viewPath: string }[],

    // Elements inside the page view waiting for its mount
    awaitingPage: [] as { element: HTMLElement; viewPath: string }[],

    // Initialize lazy hydration
    init() {
        // Clear pending mounts on reinit (e.g., TurboNav navigation)
        this.pendingMounts = [];
        this.awaitingPage = [];
        this.hydratedElements.clear();
        this.containers.clear();
        this.known = new WeakSet();

        // Inject CSS for lazy click elements (only once)
        if (!document.getElementById('djust-lazy-styles')) {
            const style = document.createElement('style');
            style.id = 'djust-lazy-styles';
            style.textContent = '.djust-lazy-click { cursor: pointer; }';
            document.head.appendChild(style);
        }

        // Create viewport observer if supported
        if ('IntersectionObserver' in window) {
            this.viewportObserver = new IntersectionObserver(
                (entries) => this.handleIntersection(entries),
                {
                    // Start loading slightly before element is visible
                    rootMargin: '50px',
                    threshold: 0
                }
            );
        }
    },

    // Handle viewport intersection
    handleIntersection(entries: any[]) {
        entries.forEach((entry: any) => {
            if (entry.isIntersecting) {
                const element = entry.target;
                this.hydrateElement(element);
                this.viewportObserver!.unobserve(element);
            }
        });
    },

    // Register an element for lazy hydration
    register(element: HTMLElement) {
        this.known.add(element);
        const lazyMode = element.getAttribute('dj-lazy') || 'viewport';

        switch (lazyMode) {
            case 'click':
                element.addEventListener('click', () => this.hydrateElement(element), { once: true });
                // Add CSS class for styling (avoids overriding inline styles)
                element.classList.add('djust-lazy-click');
                break;

            case 'hover':
                element.addEventListener('mouseenter', () => this.hydrateElement(element), { once: true });
                break;

            case 'idle':
                if ('requestIdleCallback' in window) {
                    requestIdleCallback(() => this.hydrateElement(element), { timeout: 5000 });
                } else {
                    // Fallback: use setTimeout
                    setTimeout(() => this.hydrateElement(element), 2000);
                }
                break;

            case 'viewport':
            case '':
            default:
                if (this.viewportObserver) {
                    this.viewportObserver.observe(element);
                } else {
                    // Fallback for browsers without IntersectionObserver
                    this.hydrateElement(element);
                }
                break;
        }

        if (globalThis.djustDebug) {
            djLog(`[LiveView:lazy] Registered element for lazy hydration (mode: ${lazyMode})`, element);
        }
    },

    // The address a view hydrated into `element` has on the socket (#3252): the
    // container's `data-djust-target`, else its id, else a generated one. The
    // server addresses every frame of that view with it.
    targetIdFor(element: HTMLElement) {
        let targetId = element.getAttribute('data-djust-target') || element.id;
        if (!targetId) {
            targetId = 'dj-target-' + Math.random().toString(36).slice(2, 10);
        }
        if (!element.getAttribute('data-djust-target')) {
            element.setAttribute('data-djust-target', targetId);
        }
        return targetId;
    },

    // Hydrate a single element
    hydrateElement(element: HTMLElement) {
        // Two lazy views of one class are two views: key by the container.
        const elementId = this.targetIdFor(element);

        // Prevent double hydration
        if (this.hydratedElements.has(elementId)) {
            const holder = this.containers.get(elementId);
            if (!holder || holder === element || holder.isConnected) return;
        }
        this.hydratedElements.add(elementId);
        this.containers.set(elementId, element);
        this.known.add(element);

        const viewPath = element.getAttribute('dj-view');
        if (!viewPath) {
            console.warn('[LiveView:lazy] Element missing dj-view attribute', element);
            return;
        }

        if (globalThis.djustDebug) console.log(`[LiveView:lazy] Hydrating: ${viewPath}`);

        // #4236: a root marked data-djust-transport="http" (a @live_view
        // function view) has no class any socket or stream can mount. A lazy
        // root started no page transport, so the marker is read here, before
        // the SSE and WebSocket branches; the HTTP-only transport is started
        // so its events skip the refused-mount warning too.
        const httpMarked = element.getAttribute('data-djust-transport') === 'http';
        if (httpMarked && !liveViewWS) _startHttpOnlyTransport();

        // Over SSE the view mounts with a frame of its own beside the page
        // view, once the page view is mounted (#3252): the stream is the
        // session's, there is no socket to connect.
        if (!httpMarked && liveViewWS && liveViewWS.transportName === 'sse' && liveViewWS.enabled) {
            if (liveViewWS.viewMounted) {
                this.mountElement(element, viewPath);
            } else {
                this.pendingMounts.push({ element, viewPath });
            }
            return;
        }

        // Ensure WebSocket is connected (skip in HTTP-only mode)
        if (httpMarked || window.DJUST_USE_WEBSOCKET === false || (liveViewWS && liveViewWS.httpOnly === true)) {
            const viewId = element.getAttribute('data-djust-lazy-id');
            if (viewId) {
                // Only the keyed address emitted by the server's provenance
                // registry is sent. The page endpoint never accepts a class.
                handleEvent('djust_lazy_mount', {view_id: viewId, _targetElement: element}).then((filled) => {
                    if (filled) {
                        element.removeAttribute('dj-lazy');
                        element.setAttribute('data-live-hydrated', 'true');
                        installSlotListeners(element);
                        reinitAfterDOMUpdate(element);
                    }
                    else this.hydratedElements.delete(elementId);
                });
            } else {
                this.hydratedElements.delete(elementId);
                window.dispatchEvent(new CustomEvent('djust:error', {detail: {
                    error: `The lazy view "${viewPath}" is not registered on this page.`,
                    code: 'view_unavailable', traceback: null,
                }}));
            }
            return;
        }
        let transport = liveViewWS;
        if (!transport || !transport.enabled) {
            const socket = new LiveViewWebSocket();
            setLiveViewWS(socket);
            window.djust.liveViewInstance = socket;
            socket.connect();
            transport = socket;
        }

        // Inside the page view, wait for the page's own mount: its HTML holds the
        // placeholder and would replace the content of a view mounted before it.
        if (transport.pendingPageMount && findPageViewContainer()?.contains(element)) {
            this.awaitingPage.push({ element, viewPath });
            return;
        }

        // Wait for WebSocket connection then mount
        if (isWSConnected()) {
            this.mountElement(element, viewPath);
        } else {
            // Queue mount for when WebSocket connects (handles multiple lazy elements)
            this.pendingMounts.push({ element, viewPath });
        }
    },

    // A socket opened: mount what was queued for it. Called for every
    // connection, so a view queued while the first attempt failed is not lost.
    connected() {
        this.pendingMounts = this.pendingMounts.filter(({ element }) => element.isConnected);
        if (this.pendingMounts.length) this.processPendingMounts();
    },

    // Register the lazy views an update inserted into the page.
    registerNew(scope: Root, changes: ChangeSet) {
        const selector = '[dj-view][dj-lazy]:not(html):not(head)';
        const found = changes ? _scanSet(selector, changes) : (scope || document).querySelectorAll(selector);
        found.forEach((element: any) => {
            if (!this.known.has(element)) this.register(element);
        });
    },

    // The page view is mounted, or it will not be: mount what waited for it.
    pageMounted() {
        this.pendingMounts.push(...this.awaitingPage.filter(({ element }) => element.isConnected));
        this.awaitingPage = [];
        if (this.pendingMounts.length) this.processPendingMounts();
    },

    // Process all queued mounts when WebSocket connects
    processPendingMounts() {
        if (globalThis.djustDebug) console.log(`[LiveView:lazy] Processing ${this.pendingMounts.length} pending mounts`);
        const mounts = this.pendingMounts.slice();
        this.pendingMounts = [];

        // Mount-batch optimization (v0.6.0): when 2+ lazy views are
        // hydrating together, send one mount_batch WebSocket frame
        // instead of N separate mount frames. Opt out via
        // window.DJUST_USE_MOUNT_BATCH = false.
        const useBatch = (
            mounts.length >= 2
            && window.DJUST_USE_MOUNT_BATCH !== false
            && liveViewWS
            && typeof liveViewWS.sendMessage === 'function'
            && isWSConnected()
        );
        if (useBatch) {
            const viewEntries: any[] = [];
            const urlParams = djustQueryParams(window.location.search);
            mounts.forEach(({ element, viewPath }) => {
                const targetId = this.targetIdFor(element);
                registerSlot(targetId, viewPath, null);
                installSlotListeners(element);
                const hasContent = element.innerHTML && element.innerHTML.trim().length > 0;
                viewEntries.push({
                    view: viewPath,
                    params: urlParams,
                    url: window.location.pathname,
                    target_id: targetId,
                    has_prerendered: !!hasContent,
                });
                element.removeAttribute('dj-lazy');
                element.setAttribute('data-live-hydrated', 'true');
            });
            let clientTimezone = null;
            try {
                clientTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
            } catch (_e) { /* tz detect failure — omit */ }
            liveViewWS!.sendMessage({
                type: 'mount_batch',
                views: viewEntries,
                client_timezone: clientTimezone,
            });
            return;
        }

        mounts.forEach(({ element, viewPath }) => {
            this.mountElement(element, viewPath);
        });
    },

    // Mount a specific element
    mountElement(element: HTMLElement, viewPath: string) {
        // Check if content was already pre-rendered
        const hasContent = element.innerHTML && element.innerHTML.trim().length > 0;

        if (hasContent) {
            if (globalThis.djustDebug) console.log('[LiveView:lazy] Using pre-rendered content');
        }

        // The view is mounted beside the page view and every other hydrated
        // view (#3252): it names its container, so the server adds it to the
        // socket instead of replacing the page view, and addresses every frame
        // of it with this id. Events from inside it are addressed the same way,
        // from now on: before its mount reply arrives, the server refuses them
        // instead of running them on the page view.
        const targetId = this.targetIdFor(element);
        registerSlot(targetId, viewPath, null);

        // Pass URL query params
        const urlParams = djustQueryParams(window.location.search);
        liveViewWS!.mount(viewPath, urlParams, { targetId: targetId, hasPrerendered: !!hasContent });

        // Remove lazy attribute to indicate hydration complete
        element.removeAttribute('dj-lazy');
        element.setAttribute('data-live-hydrated', 'true');

        // Bind events and hooks to the newly hydrated content
        installSlotListeners(element);
        reinitAfterDOMUpdate(element);
    },

    // Take over the lazy views in HTML another library put in the page. One
    // that was live before (htmx restores its saved copy of a page on Back)
    // shows old content and has no view behind it, so it mounts right away.
    adopt(root: Root) {
        if (!root || typeof root.querySelectorAll !== 'function') return;
        const selector = '[dj-view][dj-lazy], [dj-view][data-live-hydrated]';
        const found = Array.from(root.querySelectorAll(selector));
        if ((root as HTMLElement).matches && (root as HTMLElement).matches(selector)) found.unshift(root as HTMLElement);
        found.forEach((element) => {
            if (this.known.has(element)) return;
            element.setAttribute('dj-root', '');
            element.setAttribute('dj-liveview-root', '');
            if (this.isLazy(element)) this.register(element);
            else this.hydrateElement(element);
        });
    },

    // Check if an element is lazily loaded
    isLazy(element: HTMLElement) {
        return element.hasAttribute('dj-lazy');
    },

    // Force hydrate all lazy elements (useful for testing or SPA navigation)
    hydrateAll() {
        document.querySelectorAll('[dj-lazy]').forEach(el => {
            this.hydrateElement(el);
        });
    }
};

// Expose lazy hydration API
window.djust.lazyHydration = lazyHydrationManager;

// htmx fires this for the HTML it swaps in, and for the page it restores on
// Back. Before djust has started, its own init finds the views.
document.addEventListener('htmx:load', (event) => {
    if (window.djustInitialized) lazyHydrationManager.adopt((event as CustomEvent).detail && (event as CustomEvent).detail.elt);
});
