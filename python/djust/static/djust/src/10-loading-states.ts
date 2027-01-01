import {
    _pendingAsyncBatches,
    _pendingEventNames,
    _pendingEventRefs,
    _pendingTriggerEls,
} from './04-cache.ts';


// Global Loading Manager (Phase 5)
//
// This module, on every page, tracks which events are in flight and marks the
// body (djust-global-loading) and the element that sent the event
// (djust-loading, dj-loading.disable). The elements that watch an event
// (dj-loading="...", .show, .hide, .class, .for) are 10b-loading-elements.ts.
export const globalLoadingManager: LoadingManager = {
    // Map of element -> { originalState, modifiers }, filled by 10b.
    registeredElements: new Map(),
    pendingEvents: new Set(),
    // event name -> owner element (null for page scope) -> triggering elements.
    // DOM identity intentionally prevents a replacement with the same ID from
    // inheriting work queued on the removed component.
    pendingScopes: new Map(),

    scopeFor(element: HTMLElement | null) {
        if (!element) return null;
        // live_render also stamps data-djust-embedded on individual controls
        // as routing hints. Those hints disappear on a child morph; they are
        // not ownership boundaries. Prefer the actual view/component wrapper.
        return element.closest('[dj-view][data-djust-embedded], [data-component-id]') ||
            element.closest('[data-djust-embedded]');
    },

    syncPending() {
        this.pendingEvents.clear();
        this.pendingScopes.forEach((scopes, eventName) => {
            scopes.forEach((triggers: any, owner: any) => {
                if (!triggers.size || (owner && !owner.isConnected)) scopes.delete(owner);
            });
            if (scopes.size) this.pendingEvents.add(eventName);
            else this.pendingScopes.delete(eventName);
        });
        document.body.classList.toggle('djust-global-loading', this.pendingEvents.size > 0);
    },

    // Scan for dj-loading elements. What does it is 10b-loading-elements.ts,
    // which runs only on pages that have some (#4526).
    scanAndRegister(changes?: ChangeSet) {
        this.syncPending();
        this._scanElements?.(changes);
    },

    startLoading(eventName: string, triggerElement: FormField | null) {
        const owner = this.scopeFor(triggerElement);
        let scopes = this.pendingScopes.get(eventName);
        if (!scopes) this.pendingScopes.set(eventName, scopes = new Map());
        let triggers = scopes.get(owner);
        if (!triggers) scopes.set(owner, triggers = new Set());
        triggers.add(triggerElement || null);
        this.syncPending();

        // Apply loading state to trigger element
        if (triggerElement) {
            triggerElement.classList.add('djust-loading');

            // Check if trigger element has dj-loading.disable
            const hasDisable = triggerElement.hasAttribute('dj-loading.disable');
            if (globalThis.djustDebug) {
                djLog(`[Loading] triggerElement:`, triggerElement);
                djLog(`[Loading] hasAttribute('dj-loading.disable'):`, hasDisable);
            }
            if (hasDisable) {
                triggerElement.disabled = true;
            }
        }

        // Apply loading state to all registered elements watching this event
        this.registeredElements.forEach((config, element) => {
            if (config.eventName === eventName && this.scopeFor(element) === owner) {
                this.applyLoadingState!(element, config);
            }
        });

        if (globalThis.djustDebug) {
            djLog(`[Loading] Started: ${eventName}`);
        }
    },

    stopLoading(eventName: string, triggerElement: FormField | null) {
        // Each completion ends its own action's entry: the trigger it started
        // with, or none. A trigger-less completion must not wait on, or
        // clear, a pending action that named a trigger (#4438).
        const trigger = triggerElement || null;
        for (const batch of _pendingAsyncBatches.values()) {
            if (batch.eventName === eventName && (batch.trigger || null) === trigger) return;
        }
        // Loading scopes coalesce DOM triggers; the request registry is the
        // authority for overlapping sends from the same trigger.
        for (const ref of _pendingEventRefs) {
            if (_pendingEventNames.get(ref) === eventName &&
                (_pendingTriggerEls.get(ref) || null) === trigger) return;
        }
        const scopes = this.pendingScopes.get(eventName);
        if (!scopes) return;
        let owner: any;
        if (triggerElement) {
            // The reply can remove its trigger during morphing. Resolve from
            // the original pending record, not the trigger's current ancestry.
            for (const [scope, triggers] of scopes) {
                if (triggers.delete(triggerElement)) {
                    owner = scope;
                    break;
                }
            }
        } else if (scopes.get(null)?.delete(null)) {
            // A completion without a trigger ends the page-level, trigger-less
            // entry only: never an embedded component's work, and never a
            // page control's action still in flight (#4438).
            owner = null;
        }
        if (owner === undefined) return;
        this.syncPending();

        // Remove loading state from trigger element
        if (triggerElement) {
            triggerElement.classList.remove('djust-loading');
            // Check if trigger element has dj-loading.disable
            const hasDisable = triggerElement.hasAttribute('dj-loading.disable');
            if (hasDisable) {
                triggerElement.disabled = false;
            }
        }

        // Remove loading state from all registered elements watching this event
        this.registeredElements.forEach((config, element) => {
            if (config.eventName === eventName && this.scopeFor(element) === owner) {
                if (scopes.has(owner)) this.applyLoadingState!(element, config);
                else this.removeLoadingState!(element, config);
            }
        });

        if (globalThis.djustDebug) {
            djLog(`[Loading] Stopped: ${eventName}`);
        }
    },
};

// Expose globalLoadingManager under djust namespace
window.djust.globalLoadingManager = globalLoadingManager;
