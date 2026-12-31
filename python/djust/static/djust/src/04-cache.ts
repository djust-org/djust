import { _releaseControls } from './02-response-handler.ts';
import { applyEffects, applyRenderDom } from './02c-frame-dispatch.ts';
import { liveViewWS } from './03-websocket.ts';
import { globalLoadingManager } from './10-loading-states.ts';
import { withSlot } from './13b-view-slots.ts';


// === HTTP Fallback LiveView Client ===

// Track VDOM version for synchronization.
// `let` (NOT const) — reassigned across multiple src/ modules (websocket
// handlers, response handler). ESLint's per-file scope misses cross-file
// mutation; auto-fix would break runtime (#1351).
// eslint-disable-next-line prefer-const
export let clientVdomVersion: number | null = null;
/** Other modules cannot assign an import, so they call this. */
export function setClientVdomVersion(value: typeof clientVdomVersion) { clientVdomVersion = value; }

// Views mounted beside the page view (#3252; the logic is in 13b-view-slots.ts).
// The slot whose frame is being applied: {id, root, viewPath}, else null.
// `let` (NOT const) — reassigned by withSlot() in 13b-view-slots.ts (#1351).
// eslint-disable-next-line prefer-const
export let _activeSlot: any = null;
/** Other modules cannot assign an import, so they call this. */
export function setActiveSlot(value: typeof _activeSlot) { _activeSlot = value; }
// target_id -> the client's VDOM version for that slot's container.
export const _slotVersions = new Map();
// target_id -> {viewPath}: the slots the server has mounted for this socket.
export const _mountedSlots = new Map();

// Event sequencing (#560): monotonic ref counter for matching event
// responses to requests, and buffering server-initiated pushes during
// pending events. Uses a Set to track multiple concurrent pending refs.
// Both transports allocate from this single monotonic sequence.
let _eventRefCounter = 0;
export const _pendingEventRefs = new Set();     // refs of events awaiting server response
export const _pendingEventNames = new Map();    // ref -> event name for pending events
export const _pendingTriggerEls = new Map();    // ref -> trigger element for loading state
const _pendingEventResolvers = new Map(); // ref -> resolve() for Promise-based sendEvent (#1315)
export const _pendingEventOwners = new Map();   // ref -> transport instance
const _pendingEventOutcomes = new Map(); // ref -> settle(outcome) for pushEvent's outcome (#4322)
export const _pendingAsyncBatches = new Map();  // opaque server batch -> originating control
export const _tickBuffer: any[] = [];                  // server-initiated render frames held during pending events
const _tickBufferOwners = new WeakMap();

export function hasPendingEventRequests(transport: EventOwner) {
    return [..._pendingEventOwners.values()].some(owner => owner === transport);
}

export function bufferServerUpdate(transport: EventOwner, data: ServerFrame, received = data) {
    const order = transport?._parameterContractFrames?.get(received);
    if (order !== undefined) transport._parameterContractFrames.set(data, order);
    _tickBufferOwners.set(data, transport);
    _tickBuffer.push(data);
}

/** True while this transport holds server frames not yet applied (#560, #3658). */
export function hasHeldServerUpdates(transport: EventOwner) {
    return _tickBuffer.some(frame => _tickBufferOwners.get(frame) === transport);
}

export function takeServerUpdates(transport: EventOwner, limit = Infinity) {
    const owned = [];
    for (let index = 0; index < _tickBuffer.length && owned.length < limit;) {
        // index is a bounded local array cursor, never a wire-provided key.
        // eslint-disable-next-line security/detect-object-injection
        const frame = _tickBuffer[index];
        if (_tickBufferOwners.get(frame) === transport) {
            owned.push(frame);
            _tickBuffer.splice(index, 1);
            _tickBufferOwners.delete(frame);
        } else index += 1;
    }
    return owned;
}

export async function flushServerUpdates(transport: EventOwner) {
    // Leave unprocessed frames owned by the queue across application awaits.
    // Disconnect can discard them, and a newly started event can defer them.
    while (!hasPendingEventRequests(transport)) {
        const [frame] = takeServerUpdates(transport, 1);
        if (!frame) return;
        // A held `render` frame applies as it would have (#3658): its DOM
        // part, in the context of its slot when it names one (#3252), then
        // its effects, page-level. No nested flush: this loop is the flush.
        if (typeof frame.target_id === 'string' && frame.target_id) {
            await withSlot(frame.target_id, () => applyRenderDom(transport, frame));
        } else {
            await applyRenderDom(transport, frame);
        }
        applyEffects(frame.effects);
    }
}

/** Register before sending: even an immediate reply must find its request. */
export function registerEventRequest(transport: EventOwner, eventName: string, triggerElement: HTMLElement | null) {
    const ref = ++_eventRefCounter;
    _pendingEventRefs.add(ref);
    _pendingEventNames.set(ref, eventName);
    _pendingTriggerEls.set(ref, triggerElement);
    _pendingEventOwners.set(ref, transport);
    transport.lastEventName = eventName;
    transport.lastTriggerElement = triggerElement;
    const promise: any = new Promise(resolve => _pendingEventResolvers.set(ref, resolve));
    // #4322: how the request ended, for a hook's pushEvent(..., {outcome: true}):
    // {status, reply, error}. Rides on the promise, so every transport's
    // sendEvent hands it out unchanged.
    promise.outcome = new Promise(settle => _pendingEventOutcomes.set(ref, settle));
    // For the optimistic local writes this event answers (55-local-bindings.ts).
    promise.ref = ref;
    return { ref, promise };
}

/**
 * The outcome (#4322) of a request settled by an error frame: rejected by the
 * handler's parameter contract, rate limited, or any other server error.
 */
export function eventErrorOutcome(data: ServerFrame) {
    const error = {
        message: typeof data.error === 'string' ? data.error : null,
        code: typeof data.code === 'string' ? data.code : null,
        validation_details: data.validation_details || null,
    };
    const status = error.code === 'rate_limited' ? 'rate_limited'
        : error.validation_details ? 'rejected' : 'error';
    return { status, error };
}

/** Every async_pending carries its batch token (#4309); false when none is held. */
function rememberAsyncBatch(transport: EventOwner, data: ServerFrame, eventName: string, trigger: Element | null) {
    if (typeof data.async_batch === 'string' &&
        data.async_batch.length > 0 && data.async_batch.length <= 128 &&
        !_pendingAsyncBatches.has(data.async_batch)) {
        _pendingAsyncBatches.set(data.async_batch, { transport, eventName, trigger });
        return true;
    }
    return false;
}

/** Completion is a separate control message, not a foreground acknowledgement. */
export function completeAsyncBatch(transport: EventOwner, token: string | null, status = 'ok') {
    const batch = _pendingAsyncBatches.get(token);
    if (!batch || batch.transport !== transport) return;
    _pendingAsyncBatches.delete(token);
    if (batch.eventName) globalLoadingManager.stopLoading(batch.eventName, batch.trigger);
    // Work that failed sends no render to release them. An event or a batch
    // still running releases them when it ends.
    if (!_pendingEventRefs.size && !_pendingAsyncBatches.size) _releaseControls();
    window.djust._localBindings?.settle(token, status);
}

/**
 * Consume only an owned acknowledgement, matched by its ref. Every server frame
 * answering an event carries one (#4309): a frame without it (or with a ref
 * already settled) settles nothing here and is still applied by the caller.
 */
export function acknowledgeEventRequest(transport: EventOwner, data: ServerFrame) {
    if (['async', 'tick', 'broadcast'].includes(data.source!)) return null;
    const ref = data.ref;
    if (ref == null) return null;
    if (!_pendingEventRefs.has(ref) || _pendingEventOwners.get(ref) !== transport) return null;
    const eventName = _pendingEventNames.get(ref);
    const trigger = _pendingTriggerEls.get(ref);
    // No completion can arrive for a batch the client does not hold: the
    // acknowledgement then ends the loading state rather than leave it stuck.
    if (data.async_pending && !rememberAsyncBatch(transport, data, eventName, trigger)) {
        data.async_pending = false;
    }
    const resolve = _pendingEventResolvers.get(ref);
    const settle = _pendingEventOutcomes.get(ref);
    _pendingEventOutcomes.delete(ref);
    _pendingEventRefs.delete(ref);
    _pendingEventNames.delete(ref);
    _pendingTriggerEls.delete(ref);
    _pendingEventResolvers.delete(ref);
    _pendingEventOwners.delete(ref);
    const remaining = [..._pendingEventOwners].filter(([, owner]) => owner === transport);
    const latest = remaining.length ? remaining[remaining.length - 1][0] : null;
    transport.lastEventName = latest == null ? null : _pendingEventNames.get(latest);
    transport.lastTriggerElement = latest == null ? null : _pendingTriggerEls.get(latest);
    if (resolve) resolve(data.cancelled ? null : data);
    if (settle) {
        settle(data.cancelled
            ? { status: data.status || 'cancelled', reply: data.reply || null, error: data.error || null }
            // A refused turn (permission, login, flash) still acknowledges.
            : data.source === 'refusal'
                ? { status: 'error', reply: data, error: { message: null, code: 'refused', validation_details: null } }
                : { status: 'ok', reply: data, error: null });
    }
    return { eventName, trigger };
}

/**
 * Cancel this transport's requests, never those of a replacement connection.
 * `why` (#4322) is the outcome they settle with: {status, error, reply};
 * `cancelled` when omitted.
 */
export function cancelEventRequests(transport: EventOwner, ref: any = null, why: any = null) {
    const refs = ref == null
        ? [..._pendingEventOwners].filter(([, owner]) => owner === transport).map(([key]) => key)
        : [ref];
    for (const key of refs) {
        const event = acknowledgeEventRequest(transport, { ...why, ref: key, cancelled: true });
        if (event?.eventName) globalLoadingManager.stopLoading(event.eventName, event.trigger);
        if (event) window.djust._localBindings?.settle(key, why?.status || 'cancelled');
    }
    if (ref == null) {
        for (const [token, batch] of _pendingAsyncBatches) {
            if (batch.transport === transport) completeAsyncBatch(transport, token, why?.status || 'cancelled');
        }
    }
    // No render answers these requests (an `ok` one was rendered already, and
    // its controls may still wait for background work).
    if (why?.status !== 'ok') _releaseControls();
}

// State management for decorators
export const debounceTimers = new Map(); // Map<handlerName, {timerId, firstCallTime}>
export const throttleState = new Map();  // Map<handlerName, {lastCall, timeoutId, pendingData}>
export const optimisticUpdates = new Map(); // Map<eventName, {element, originalState}>
export const pendingEvents = new Set(); // Set<eventName> (for loading indicators)

// Event sequencing (#560): expose accessors for testing
window.djust._getEventSeqState = function() {
    return {
        // Legacy scalar accessors (null when empty, first ref when non-empty)
        pendingEventRef: _pendingEventRefs.size > 0 ? Array.from(_pendingEventRefs)[0] : null,
        pendingEventName: _pendingEventRefs.size > 0
            ? _pendingEventNames.get(Array.from(_pendingEventRefs)[0]) || null
            : null,
        // Set-based accessors
        pendingEventRefs: Array.from(_pendingEventRefs),
        tickBufferLength: _tickBuffer.length,
        eventRefCounter: _eventRefCounter,
    };
};
window.djust._pushTickBuffer = function(data: ServerFrame, transport: EventOwner) {
    bufferServerUpdate(transport || _pendingEventOwners.values().next().value || liveViewWS, data);
};
