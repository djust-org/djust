import { _warnDeadScripts, liveViewWS } from './03-websocket.ts';
import {
    _activeSlot,
    _pendingEventOwners,
    acknowledgeEventRequest,
    clientVdomVersion,
    setClientVdomVersion,
} from './04-cache.ts';
import { _invalidateRenderParameterContracts, _refreshRenderParameterContracts } from './08-event-parsing.ts';
import { clearOptimisticState, getLiveViewRoot, reinitAfterDOMUpdate } from './09-event-binding.ts';
import { globalLoadingManager } from './10-loading-states.ts';
import { _httpFallbackResync, _localEventTransport } from './11-event-handler.ts';
import {
    _parseRootFrameHtml,
    _withOwnedChildMount,
    applyDjUpdateElements,
    applyPatches,
    morphChildren,
    setBroadcastUpdate,
    syncBroadcastTextareas,
} from './12-vdom-patch.ts';
import { slotFrameFields } from './13b-view-slots.ts';


// ============================================================================
// Centralized Response Handler (WebSocket + HTTP)
// ============================================================================

/**
 * Drop CLIENT-OWNED frame flags from an INBOUND server frame.
 *
 * ``_deferred`` is set by the client on frames we deliberately deferred while a
 * user event was pending (see `_tickBuffer`), and the version check uses it to
 * tell our own deferral from a dropped patch (#2829). It must therefore never
 * be settable from the wire — otherwise a server (or anything that can write to
 * the transport) could suppress the dropped-patch detection for a frame.
 *
 * Every transport that hands a server frame to `handleServerResponse` calls
 * this first: the WebSocket (`03-websocket.ts`), SSE (`03b-sse.ts`) and the
 * HTTP fallback (`11-event-handler.ts`). One helper rather than an inline
 * `delete` per transport, so a future transport cannot quietly omit it. The
 * deferred REPLAY calls `handleServerResponse` directly and so keeps our own
 * marker.
 *
 * @param {object} data - Parsed inbound frame (mutated in place)
 * @returns {object} the same frame
 */
export function stripClientOwnedFrameFlags(data: Params): Params {
    if (data && typeof data === 'object') {
        delete data._deferred;
        delete data._versionConsumed;
    }
    return data;
}

/**
 * Check whether the global WebSocket connection is open and ready.
 * @returns {boolean}
 */
export function isWSConnected() {
    return liveViewWS && liveViewWS.ws && liveViewWS.ws.readyState === WebSocket.OPEN;
}

/**
 * Remove the 'optimistic-pending' CSS class from all elements.
 * Called after server confirms state to clear optimistic UI indicators.
 */
export function clearOptimisticPending() {
    document.querySelectorAll('.optimistic-pending').forEach(el => {
        el.classList.remove('optimistic-pending');
    });
}

/** Morph a server-rendered child subtree without replacing its owner wrapper. */
export function applyEmbeddedUpdate(data: ServerFrame, transport?: EventOwner) {
    if (typeof data.view_id !== 'string' || !data.view_id || typeof data.html !== 'string') {
        if (globalThis.djustDebug) console.warn('[LiveView] Invalid embedded update');
        return false;
    }
    // An embedded view's id is unique per root view, not per page: a frame for a
    // slot looks inside the slot's container (#3252).
    const scope = (_activeSlot && _activeSlot.root) || document;
    const container = scope.querySelector(`[data-djust-embedded="${CSS.escape(data.view_id)}"]`);
    if (!container) return false;
    const incoming = document.createElement('div');
    // codeql[js/xss] -- html is rendered by the trusted Django/Rust server template engine
    incoming.innerHTML = data.html;
    morphChildren(container, incoming);
    _warnDeadScripts(container);
    _refreshRenderParameterContracts(transport!, data);
    reinitAfterDOMUpdate();
    return true;
}

/** A `render` frame's embedded-child part (`view_id`), on every wire; background frames cannot acknowledge an event. */
export async function handleEmbeddedResponse(data: ServerFrame, transport: EventOwner) {
    // Capture ownership before morphing: the response may remove its trigger.
    const tracked = data.ref != null && _pendingEventOwners.get(data.ref) === transport;
    if (tracked && !data.async_pending) _releaseControls();
    const applied = applyEmbeddedUpdate(data, transport);
    // A legitimate reply may arrive after its owner was removed. Settle its
    // own request rather than leaking the promise, but reject malformed frames.
    if (!applied && (!tracked || typeof data.view_id !== 'string' || !data.view_id ||
        typeof data.html !== 'string')) return false;
    // Background results, released activity events (whose request the queueing
    // noop settled) and the HTTP fallback (settled by its own request) answer
    // no pending request by ref here (#4309).
    if (!tracked || data.source === 'async') return true;
    const event = acknowledgeEventRequest(transport, data);
    if (event?.eventName && !data.async_pending) globalLoadingManager.stopLoading(event.eventName, event.trigger);
    // The frames held back meanwhile are flushed after this frame's effects
    // (finishRenderFrame, 02c-frame-dispatch.ts).
    return true;
}

/**
 * Centralized server response handler for both WebSocket and HTTP fallback.
 * Eliminates code duplication and ensures consistent behavior.
 *
 * @param {Object} data - Server response data
 * @param {string} eventName - Name of the event that triggered this response
 * @param {HTMLElement} triggerElement - Element that triggered the event
 * @param {Object|null} transport - Connection/local operation owning this response
 * @returns {boolean} - True if handled successfully, false otherwise
 */
/**
 * The `<form>` a server `reset_form` applies to.
 *
 * The form the event came from: the triggering form itself (a `dj-submit`) or
 * the form that contains the triggering element (a reset button, a field).
 * With no such form (a button outside any form, a URL change), the root's form
 * only when it has exactly one: on a page with several forms there is no way
 * to tell which one the server reset, and resetting the first one cleared an
 * unrelated draft (a chat composer above the form that was opened).
 *
 * @param {Element|null} triggerElement element that sent the event
 * @param {Element|null} root the view's root (a view slot), else `[dj-root]`
 * @returns {HTMLFormElement|null}
 */
/**
 * Reset the event's form when the frame asks for it (`reset_form`). Every
 * frame that answers an event may carry it, a `noop` included: a handler that
 * resets a form without changing rendered state still resets it (#4129).
 *
 * @param {Object} data the frame
 * @param {Element|null} triggerElement element that sent the event
 */
function applyFormReset(data: Params, triggerElement: Element|null) {
    if (!data || !data.reset_form) return;
    const form = formToReset(triggerElement as HTMLElement | null, _activeSlot ? _activeSlot.root : null);
    if (globalThis.djustDebug) console.log('[LiveView] Resetting form', form);
    if (form) form.reset();
}

export function formToReset(triggerElement: HTMLElement | null, root: Root) {
    if (triggerElement && triggerElement.isConnected && triggerElement.closest) {
        const own = triggerElement.closest('form');
        if (own) return own;
    }
    const scope = root || document.querySelector('[dj-root]');
    if (!scope) return null;
    const forms = scope.querySelectorAll('form');
    return forms.length === 1 ? forms[0] : null;
}

window.djust.formToReset = formToReset;

/** dj-lock: release every locked element (see `_lockElement`, 09-event-binding.ts). */
function _unlockLockedElements() {
    document.querySelectorAll('[data-djust-locked]').forEach(el => {
        el.removeAttribute('data-djust-locked');
        if (el.tagName === 'BUTTON' || el.tagName === 'INPUT' ||
            el.tagName === 'SELECT' || el.tagName === 'TEXTAREA') {
            (el as FormField).disabled = false;
        } else {
            el.classList.remove('djust-locked');
        }
    });
}

/**
 * End what a sent event did to its control: put a dj-disable-with label back
 * and release dj-lock. Every answer does this, an error, a rate limit, a lost
 * connection and an embedded view's answer included, or the control stays
 * disabled for good.
 */
export function _releaseControls() {
    document.querySelectorAll('[data-djust-original-text]').forEach(el => {
        el.textContent = el.getAttribute('data-djust-original-text');
        el.removeAttribute('data-djust-original-text');
        // Only what the submit itself disabled: a button that was
        // already disabled stays so.
        if (!el.hasAttribute('data-djust-was-disabled')) (el as FormField).disabled = false;
        el.removeAttribute('data-djust-was-disabled');
    });
    _unlockLockedElements();
}

export async function handleServerResponse(data: ServerFrame, eventName: string | null, triggerElement: HTMLElement | null, transport: any = null) {
    try {
        // Handle version tracking and mismatch
        if (data.version !== undefined) {
            if (clientVdomVersion === null) {
                setClientVdomVersion(data.version);
                if (globalThis.djustDebug) console.log('[LiveView] Initialized VDOM version:', clientVdomVersion);
            } else if (data._deferred && data._versionConsumed) {
                // A deferred frame whose version was ALREADY consumed at
                // receipt (see _tickBuffer, 03-websocket.ts): the gap between it
                // and the cursor is our own deferral, not a dropped patch, so
                // applying it must not trigger a recovery (#2829). Forward only —
                // a flush runs after later frames may have advanced the cursor.
                //
                // `_versionConsumed` is load-bearing: a deferred frame whose
                // version was NOT consumed (the buffer site declined it because
                // it was non-contiguous) must FALL THROUGH to the strict check
                // below. Advancing for it here would vouch for the versions in
                // between and swallow the drop permanently — which is exactly
                // what an unconditional advance did on the noop-close path,
                // where no strict check runs on the closing frame.
                setClientVdomVersion(Math.max(clientVdomVersion, data.version));
            } else if (clientVdomVersion !== data.version - 1 && !data.hotreload) {
                // Version mismatch - force full reload (skip check for hot reload)
                if (globalThis.djustDebug) {
                    console.warn('[LiveView] VDOM version mismatch!');
                    console.warn(`  Expected v${clientVdomVersion + 1}, got v${data.version}`);
                }

                clearOptimisticState(eventName!);

                // Request full HTML for recovery morph
                if (isWSConnected()) {
                    liveViewWS!.sendMessage({ type: 'request_html', ...slotFrameFields(_activeSlot && _activeSlot.id) });
                } else {
                    window.location.reload();
                }

                globalLoadingManager.stopLoading(eventName!, triggerElement);
                return true;
            } else {
                // Normal in-order frame: advance the cursor.
                setClientVdomVersion(data.version);
            }
        }

        // dj-disable-with: put the pre-submit text back BEFORE the response's
        // patches, so they apply to the server's baseline and have the last
        // word on text and `disabled` (restoring after them overwrote a label
        // the same response had just rendered, #3963). dj-lock: unlock BEFORE
        // the patches too, so a control the response renders `disabled` (or a
        // class it renders) stays as rendered (#3975).
        if (!data.async_pending) _releaseControls();

        // Clear optimistic state BEFORE applying changes
        clearOptimisticState(eventName!);

        // Global cleanup of lingering optimistic-pending classes
        clearOptimisticPending();

        // Apply patches (efficient incremental updates)
        // Empty patches array = server confirmed no DOM changes needed (no-op success)
        if (data.patches && Array.isArray(data.patches) && data.patches.length === 0) {
            _refreshRenderParameterContracts(transport, data);
            if (globalThis.djustDebug) console.log('[LiveView] No DOM changes needed (0 patches)');
        }
        else if (data.patches && Array.isArray(data.patches) && data.patches.length > 0) {
            if (globalThis.djustDebug) console.log('[LiveView] Applying', data.patches.length, 'patches');

            // Store timing info globally for debug panel access
            window._lastPatchTiming = data.timing;
            // Store comprehensive performance data if available
            window._lastPerformanceData = data.performance;

            // For broadcast patches (from other users via push_to_view),
            // tell preserveFormValues to accept remote content instead of
            // restoring the focused element's stale local value.
            setBroadcastUpdate(!!data.broadcast);
            // Sticky LiveViews (Phase B): this path handles ROOT patches
            // only. Sticky-targeted patches arrive via the ``sticky_update``
            // frame and are routed through 45-child-view.ts's
            // ``handleStickyUpdate`` with a scoped ``rootEl``. No ambiguity
            // here — calling applyPatches(data.patches) with the default
            // null rootEl is correct for the root view.
            // `_applyIf` is set by the page-POST fallback for a patch answer
            // (11-event-handler.ts): a function, so never from the wire.
            // #4001: the patches report what they changed, so the rescans
            // after them cover the change, not the page.
            const changes = {};
            const success = await applyPatches(data.patches, null,
                typeof data._applyIf === 'function' ? data._applyIf : null, changes);
            setBroadcastUpdate(false);

            // For broadcast patches, sync textarea .value from .textContent.
            // VDOM patches update textContent directly (not via innerHTML),
            // so preserveFormValues never runs. Textarea .value is separate
            // from .textContent after initial render — must sync explicitly.
            // Routed through the shared sweep so the dj-update="ignore"
            // per-field opt-out (#1991) is honored here too (parallel-path
            // #1646 — the helper lives once, in 12-vdom-patch.ts).
            if (data.broadcast) {
                syncBroadcastTextareas(getLiveViewRoot());
            }

            if (success === false) {
                _invalidateRenderParameterContracts(transport, data);
                // Patches failed — likely due to {% if %} blocks shifting DOM structure.
                // Request full HTML from server for DOM morphing (on-demand, not sent
                // with every response to avoid bandwidth regression).
                // (Not when the fallback withheld the patches because the DOM
                // had changed: nothing failed, and the resync below is the plan.)
                if (!data._applyIfRefused) console.warn(
                    '[LiveView] VDOM patches failed. This usually happens when {% if %} blocks ' +
                    'add/remove DOM elements, shifting sibling positions.\n' +
                    'Fix: Use style="display:none" toggling instead of {% if %} for elements:\n' +
                    '  <div style="{% if not show %}display:none{% endif %}">...</div>\n' +
                    'Requesting recovery HTML from server.'
                );

                // Revert VDOM version — recovery response will set the correct version
                if (data.version !== undefined) setClientVdomVersion(data.version - 1);

                if (isWSConnected()) {
                    liveViewWS!.sendMessage({ type: 'request_html', ...slotFrameFields(_activeSlot && _activeSlot.id) });
                } else if (transport && transport === _localEventTransport) {
                    // Page-POST fallback (#4108): fetch the page and morph it in.
                    await _httpFallbackResync();
                } else {
                    // No WebSocket available — last resort page reload
                    window.location.reload();
                }

                globalLoadingManager.stopLoading(eventName!, triggerElement);
                return true;
            }

            if (globalThis.djustDebug) console.log('[LiveView] Patches applied successfully');

            // Final cleanup
            clearOptimisticPending();

            // Ensure dj-mounted is active for elements added by VDOM patches
            if (!window.djust._mountReady) window.djust._mountReady = true;

            _refreshRenderParameterContracts(transport, data);
            reinitAfterDOMUpdate(undefined, changes);
        }
        // Apply full HTML update (fallback)
        else if (data.html) {
            if (globalThis.djustDebug) console.log('[LiveView] Applying full HTML update');
            setBroadcastUpdate(!!data.broadcast);
            const liveviewRoot = getLiveViewRoot();
            if (!liveviewRoot) {
                globalLoadingManager.stopLoading(eventName!, triggerElement);
                window.location.reload();
                return false;
            }
            // Page-POST fallback (#4108): elements still playing a dj-remove
            // exit are not part of the page being morphed in.
            if (transport && transport === _localEventTransport) {
                globalThis.djust.djRemove?.finishPendingRemovals(liveviewRoot);
            }
            // Parsed in the root's namespace (an SVG / MathML root keeps its
            // children SVG / MathML), inert.
            const newRoot = _parseRootFrameHtml(data.html, liveviewRoot);

            // Handle dj-update="append|prepend|ignore" for efficient list updates.
            // applyDjUpdateElements always morphs the whole tree (#4283), which
            // preserves JS state (canvas contexts, event listeners, hook
            // properties) better than innerHTML replacement.
            _withOwnedChildMount(data.owned_children,
                () => applyDjUpdateElements(liveviewRoot, newRoot as HTMLElement));

            clearOptimisticPending();

            setBroadcastUpdate(false);
            // Ensure dj-mounted is active for elements added by HTML update
            if (!window.djust._mountReady) window.djust._mountReady = true;
            _refreshRenderParameterContracts(transport, data);
            reinitAfterDOMUpdate();
        }
        // (No DOM part: an acknowledgement. Its effects are the caller's,
        // applyRenderFrame in 02c-frame-dispatch.ts, after this returns.)

        // A deferred save's catch-up (or a later committed turn) has reached
        // this owner's DOM. Do not clear saving status for rejected, malformed
        // or broadcast frames, which do not confirm this owner's state.
        const appliedFrame = Array.isArray(data.patches) || !!data.html;
        const renderedView = typeof data.view === 'string' ? data.view : (transport?.primaryViewPath || null);
        const renderedTarget = typeof data.target_id === 'string' ? data.target_id : null;
        if (!data.broadcast && data.source !== 'broadcast' && appliedFrame) {
            window.dispatchEvent(new CustomEvent('djust:rendered', {detail: {
                view: renderedView,
                target_id: renderedTarget,
            }}));
        }
        // Every applied frame, whoever caused it (a server push, a tick, an
        // async result, this page's own event), after the DOM is updated: for
        // client code that re-syncs after any patch. ``source`` says which.
        if (appliedFrame) {
            window.dispatchEvent(new CustomEvent('djust:patched', {detail: {
                view: renderedView,
                target_id: renderedTarget,
                source: typeof data.source === 'string' && data.source ? data.source : 'event',
            }}));
        }

        // Handle form reset
        applyFormReset(data, triggerElement);

        // Forward debug info to debug panel (HTTP-only mode)
        if (data._debug && window.djustDebugPanel && typeof window.djustDebugPanel.processDebugInfo === 'function') {
            window.djustDebugPanel.processDebugInfo(data._debug);
        }

        // Stop loading state (unless server has async work pending)
        // For async completion responses, data.event_name identifies which
        // loading state to clear (since lastEventName was already consumed).
        const loadingEventName = eventName || data.event_name;
        if (!data.async_pending) {
            if (loadingEventName) {
                globalLoadingManager.stopLoading(loadingEventName, triggerElement);
            }

            // dj-lock: the unlock runs before the patches (above), not here (#3975).
        } else if (globalThis.djustDebug) {
            djLog('[LiveView] Keeping loading state — async work pending');
        }
        return true;

    } catch (error) {
        _invalidateRenderParameterContracts(transport, data);
        if (globalThis.djustDebug) console.error('[LiveView] Error in handleServerResponse:', error);
        globalLoadingManager.stopLoading(eventName!, triggerElement);
        return false;
    }
}
