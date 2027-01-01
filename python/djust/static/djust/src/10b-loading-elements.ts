import { _scanSet } from './09-event-binding.ts';
import { globalLoadingManager } from './10-loading-states.ts';

// ============================================================================
// dj-loading — the elements that show, hide or change while an event runs
// ============================================================================
//
// Handles dj-loading="event", dj-loading.disable, .class, .show, .hide and .for.
// Adds its methods to the manager of 10-loading-states.ts, which knows what is
// in flight and calls them.

const _loadingElements: Partial<LoadingManager> & ThisType<Required<LoadingManager>> = {
    // Register an element with dj-loading attributes
    register(element: FormField, eventName: string) {
        const modifiers = [];
        const originalState: Params = {};

        // Shorthand form: ``dj-loading="event_name"`` (v0.5.1). Treat as an
        // implicit ``.show`` modifier — the element is hidden by default and
        // becomes visible (display:block) while the named event is in-flight.
        // Auto-hide on register so authors don't need inline ``style="display:none"``.
        if (element.hasAttribute('dj-loading')) {
            modifiers.push({ type: 'show' });
            // Record the ORIGINAL display (if the author set one explicitly,
            // use it for the visible phase); then force display:none so the
            // element starts hidden.
            const priorDisplay = element.style.display;
            originalState.display = 'none';
            originalState.visibleDisplay = (priorDisplay && priorDisplay !== 'none') ? priorDisplay : 'block';
            element.style.display = 'none';
        }

        // Parse dj-loading.* attributes
        Array.from(element.attributes).forEach(attr => {
            const match = attr.name.match(/^dj-loading\.(.+)$/);
            if (match) {
                const modifier = match[1];
                if (modifier === 'disable') {
                    modifiers.push({ type: 'disable' });
                    // djust-loading: 10-loading-states.ts disabled it, for an
                    // event sent before this module had loaded.
                    originalState.disabled = element.disabled && !element.classList.contains('djust-loading');
                } else if (modifier === 'show') {
                    modifiers.push({ type: 'show' });
                    // Store original inline display to restore when loading stops
                    originalState.display = element.style.display;
                    // Determine display value to use when showing:
                    // 1. Use attribute value if specified (e.g., dj-loading.show="flex")
                    // 2. Otherwise default to 'block'
                    originalState.visibleDisplay = attr.value || 'block';
                } else if (modifier === 'hide') {
                    modifiers.push({ type: 'hide' });
                    // Store computed display to properly restore when loading stops
                    const computedDisplay = getComputedStyle(element).display;
                    originalState.display = computedDisplay !== 'none' ? computedDisplay : (element.style.display || 'block');
                } else if (modifier === 'class') {
                    const className = attr.value;
                    if (className) {
                        modifiers.push({ type: 'class', value: className });
                    }
                }
            }
        });

        if (modifiers.length > 0) {
            this.registeredElements.set(element, { eventName, modifiers, originalState });
            if (globalThis.djustDebug) {
                djLog(`[Loading] Registered element for "${eventName}":`, modifiers);
            }
        }
    },

    // Scan and register all elements with dj-loading attributes
    // `changes` (#4001): after a patch, only the elements it inserted or
    // re-attributed; one it left alone is registered already.
    _scanElements(changes?: ChangeSet) {
        // Clean up entries for elements no longer in the DOM (e.g. after morphdom/patches)
        this.registeredElements.forEach((_config, element) => {
            if (!element.isConnected) {
                this.registeredElements.delete(element);
            }
        });

        // Use targeted attribute selectors for better performance on large pages
        const selectors = [
            '[dj-loading]',
            '[dj-loading\\.disable]',
            '[dj-loading\\.show]',
            '[dj-loading\\.hide]',
            '[dj-loading\\.class]',
            '[dj-loading\\.for]'
        ].join(',');

        const loadingElements = _scanSet(selectors, changes);
        loadingElements.forEach((element: any) => {
            // Skip elements already registered — preserves originalState captured
            // before loading started (client-side loading modifies DOM styles,
            // and re-registering would capture the loading state as "original")
            if (this.registeredElements.has(element)) return;
            // Determine associated event name:
            // 1. Shorthand: dj-loading="event_name" (v0.5.1)
            // 2. Explicit: dj-loading.for="event_name" (works on any element)
            // 3. Implicit: from the element's own dj-click, dj-submit, etc.
            let eventName = element.getAttribute('dj-loading') || element.getAttribute('dj-loading.for');
            if (!eventName) {
                const eventAttr: any = Array.from(element.attributes).find(
                    (attr: any) => attr.name.startsWith('dj-') && !attr.name.startsWith('dj-loading')
                );
                eventName = eventAttr ? eventAttr.value : null;
            }
            if (eventName) {
                this.register(element as FormField, eventName);
            }
        });
        this.registeredElements.forEach((config, element) => {
            if (this.pendingScopes.get(config.eventName)?.has(this.scopeFor(element))) {
                this.applyLoadingState(element, config);
            } else if (config.modifiers.some((modifier: any) => modifier.type === 'show')) {
                // The server's HTML knows nothing of the inline style that
                // hides an idle indicator, so an update can take it away.
                this.hideIdle(element, config);
            }
        });
        if (globalThis.djustDebug) {
            djLog(`[Loading] Scanned ${this.registeredElements.size} elements with dj-loading attributes`);
        }
    },

    applyLoadingState(element: FormField, config: Params) {
        config.modifiers.forEach((modifier: any) => {
            if (modifier.type === 'disable') {
                element.disabled = true;
            } else if (modifier.type === 'show') {
                // Use stored visible display value (supports dj-loading.show="flex" etc.)
                element.style.display = config.originalState.visibleDisplay || 'block';
            } else if (modifier.type === 'hide') {
                element.style.display = 'none';
            } else if (modifier.type === 'class') {
                element.classList.add(modifier.value);
            }
        });
    },

    hideIdle(element: HTMLElement, config: Params) {
        const idle = config.originalState.display || 'none';
        if (element.style.display !== idle) element.style.display = idle;
    },

    removeLoadingState(element: FormField, config: Params) {
        config.modifiers.forEach((modifier: any) => {
            if (modifier.type === 'disable') {
                element.disabled = config.originalState.disabled || false;
            } else if (modifier.type === 'show') {
                this.hideIdle(element, config);
            } else if (modifier.type === 'hide') {
                element.style.display = config.originalState.display || '';
            } else if (modifier.type === 'class') {
                element.classList.remove(modifier.value);
            }
        });
    }
};
Object.assign(globalLoadingManager, _loadingElements);
