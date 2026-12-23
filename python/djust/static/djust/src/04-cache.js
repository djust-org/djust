
// === HTTP Fallback LiveView Client ===

// Track VDOM version for synchronization.
// `let` (NOT const) — reassigned across multiple src/ modules (websocket
// handlers, response handler). ESLint's per-file scope misses cross-file
// mutation; auto-fix would break runtime (#1351).
// eslint-disable-next-line prefer-const
let clientVdomVersion = null;

// Views mounted beside the page view (#3252; the logic is in 13b-view-slots.js).
// The slot whose frame is being applied: {id, root, viewPath}, else null.
// `let` (NOT const) — reassigned by withSlot() in 13b-view-slots.js (#1351).
// eslint-disable-next-line prefer-const
let _activeSlot = null;
// target_id -> the client's VDOM version for that slot's container.
const _slotVersions = new Map();
// target_id -> {viewPath}: the slots the server has mounted for this socket.
const _mountedSlots = new Map();

// Event sequencing (#560): monotonic ref counter for matching event
// responses to requests, and buffering server-initiated pushes during
// pending events. Uses a Set to track multiple concurrent pending refs.
// Both transports allocate from this single monotonic sequence.
let _eventRefCounter = 0;
const _pendingEventRefs = new Set();     // refs of events awaiting server response
const _pendingEventNames = new Map();    // ref -> event name for pending events
const _pendingTriggerEls = new Map();    // ref -> trigger element for loading state
const _pendingEventResolvers = new Map(); // ref -> resolve() for Promise-based sendEvent (#1315)
const _pendingEventOwners = new Map();   // ref -> transport instance
const _pendingEventOutcomes = new Map(); // ref -> settle(outcome) for pushEvent's outcome (#4322)
const _pendingAsyncBatches = new Map();  // opaque server batch -> originating control
const _tickBuffer = [];                  // server-initiated render frames held during pending events
const _tickBufferOwners = new WeakMap();

function hasPendingEventRequests(transport) {
    return [..._pendingEventOwners.values()].some(owner => owner === transport);
}

function bufferServerUpdate(transport, data, received = data) {
    const order = transport?._parameterContractFrames?.get(received);
    if (order !== undefined) transport._parameterContractFrames.set(data, order);
    _tickBufferOwners.set(data, transport);
    _tickBuffer.push(data);
}

/** True while this transport holds server frames not yet applied (#560, #3658). */
function hasHeldServerUpdates(transport) {
    return _tickBuffer.some(frame => _tickBufferOwners.get(frame) === transport);
}

function takeServerUpdates(transport, limit = Infinity) {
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

async function flushServerUpdates(transport) {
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
function registerEventRequest(transport, eventName, triggerElement) {
    const ref = ++_eventRefCounter;
    _pendingEventRefs.add(ref);
    _pendingEventNames.set(ref, eventName);
    _pendingTriggerEls.set(ref, triggerElement);
    _pendingEventOwners.set(ref, transport);
    transport.lastEventName = eventName;
    transport.lastTriggerElement = triggerElement;
    const promise = new Promise(resolve => _pendingEventResolvers.set(ref, resolve));
    // #4322: how the request ended, for a hook's pushEvent(..., {outcome: true}):
    // {status, reply, error}. Rides on the promise, so every transport's
    // sendEvent hands it out unchanged.
    promise.outcome = new Promise(settle => _pendingEventOutcomes.set(ref, settle));
    // For the optimistic local writes this event answers (55-local-bindings.js).
    promise.ref = ref;
    return { ref, promise };
}

/**
 * The outcome (#4322) of a request settled by an error frame: rejected by the
 * handler's parameter contract, rate limited, or any other server error.
 */
function eventErrorOutcome(data) {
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
function rememberAsyncBatch(transport, data, eventName, trigger) {
    if (typeof data.async_batch === 'string' &&
        data.async_batch.length > 0 && data.async_batch.length <= 128 &&
        !_pendingAsyncBatches.has(data.async_batch)) {
        _pendingAsyncBatches.set(data.async_batch, { transport, eventName, trigger });
        return true;
    }
    return false;
}

/** Completion is a separate control message, not a foreground acknowledgement. */
function completeAsyncBatch(transport, token, status = 'ok') {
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
function acknowledgeEventRequest(transport, data) {
    if (['async', 'tick', 'broadcast'].includes(data.source)) return null;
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
function cancelEventRequests(transport, ref = null, why = null) {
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
const debounceTimers = new Map(); // Map<handlerName, {timerId, firstCallTime}>
const throttleState = new Map();  // Map<handlerName, {lastCall, timeoutId, pendingData}>
const optimisticUpdates = new Map(); // Map<eventName, {element, originalState}>
const pendingEvents = new Set(); // Set<eventName> (for loading indicators)
const resultCache = new Map(); // Map<cacheKey, {expiresAt, renders, slotId}>
// Counts what changed the page: patches (12-vdom-patch.js) and every rescan
// after an HTML update (09-event-binding.js). See cachedAnswerShown.
// eslint-disable-next-line prefer-const
let _domRenders = 0;
const pendingCacheRequests = new Map(); // Map<requestId, {cacheKey, ttl, timeoutId}>
const CACHE_MAX_SIZE = 100; // Maximum number of cached entries (LRU eviction)
const PENDING_CACHE_TIMEOUT = 30000; // Cleanup pending cache requests after 30 seconds

// Cache configuration from server (event_name -> {ttl, key_params})
const cacheConfig = new Map();

/**
 * Add entry to cache with LRU eviction
 * @param {string} cacheKey - Cache key
 * @param {Object} value - Value to cache {expiresAt, renders, slotId}
 */
function addToCache(cacheKey, value) {
    // If key exists, delete it first to update insertion order (for LRU)
    if (resultCache.has(cacheKey)) {
        resultCache.delete(cacheKey);
    }

    // Evict oldest entries if cache is full
    while (resultCache.size >= CACHE_MAX_SIZE) {
        const oldestKey = resultCache.keys().next().value;
        resultCache.delete(oldestKey);
        if (globalThis.djustDebug) {
            djLog(`[LiveView:cache] Evicted (LRU): ${oldestKey}`);
        }
    }

    resultCache.set(cacheKey, value);
}

/**
 * Set cache configuration for handlers (called during mount)
 * @param {Object} config - Map of handler names to cache config {ttl, key_params}
 */
function setCacheConfig(config) {
    if (!config) return;

    Object.entries(config).forEach(([handlerName, handlerConfig]) => {
        cacheConfig.set(handlerName, handlerConfig);
        if (globalThis.djustDebug) {
            djLog(`[LiveView:cache] Configured cache for ${handlerName}:`, handlerConfig);
        }
    });
}

// Expose setCacheConfig under djust namespace
window.djust.setCacheConfig = setCacheConfig;

/**
 * Build a cache key from event name and parameters.
 *
 * Cache keys are deterministic: the same event name + params will always produce
 * the same key. This is intentional - it allows caching across repeated requests.
 *
 * Cache keys are NOT namespaced per view. The page view's own mount clears the
 * cache (`installMountEventConfig`, 05-handler-rate-limit.js), so entries do not
 * survive a navigation — but within one page they are shared: sticky children,
 * components, and lazily-hydrated sibling views all mount onto the same socket
 * and keep their entries (#2721). Two views on one page whose handlers share a
 * name and are called with the same params therefore share a cache entry. Use
 * `key_params` in the `@cache` decorator to disambiguate if needed.
 *
 * @param {string} eventName - The event handler name
 * @param {Object} params - Event parameters
 * @param {Array<string>} keyParams - Which params to include in key (if specified)
 * @returns {string} Cache key in format "eventName:param1=value1:param2=value2"
 */
function buildCacheKey(eventName, params, keyParams = null) {
    // Filter out internal params (starting with _)
    const cacheParams = {};
    let usedKeyParams = false;

    if (keyParams && keyParams.length > 0) {
        // Try to use specified key params
        keyParams.forEach(key => {
            if (Object.prototype.hasOwnProperty.call(params, key)) {
                // eslint-disable-next-line security/detect-object-injection
                cacheParams[key] = params[key];
                usedKeyParams = true;
            }
        });
    }

    // If no keyParams specified OR none of the keyParams were found in params,
    // fall back to using all non-internal params for the cache key
    if (!usedKeyParams) {
        Object.keys(params).forEach(key => {
            if (!key.startsWith('_')) {
                // eslint-disable-next-line security/detect-object-injection
                cacheParams[key] = params[key];
            }
        });
    }

    // Build key: eventName:param1=value1:param2=value2
    const paramParts = Object.keys(cacheParams)
        .sort()
        // eslint-disable-next-line security/detect-object-injection
        .map(k => `${k}=${JSON.stringify(cacheParams[k])}`)
        .join(':');

    return paramParts ? `${eventName}:${paramParts}` : eventName;
}

/**
 * Whether the page still shows this request's cached answer, so that sending
 * it again would change nothing. An answer's patches lead from one render to
 * the next: they cannot be replayed on any other, and the server would not
 * know. So an entry ends with the next change to the page, whoever made it,
 * and does not count while an event that may change it is unanswered.
 * @param {string} cacheKey - The cache key to check
 * @param {string|null} slotId - The view beside the page view that would run the event
 * @returns {boolean}
 */
function cachedAnswerShown(cacheKey, slotId) {
    const cached = resultCache.get(cacheKey);
    if (!cached) return false;
    if (cached.expiresAt <= Date.now() || cached.renders !== _domRenders) {
        resultCache.delete(cacheKey);
        return false;
    }
    return cached.slotId === slotId && _pendingEventRefs.size === 0;
}

/**
 * Clear all cached results.
 * Useful when data has changed and cached responses are stale.
 */
function clearCache() {
    const size = resultCache.size;
    resultCache.clear();
    if (globalThis.djustDebug) {
        djLog(`[LiveView:cache] Cleared all ${size} cached entries`);
    }
}

/**
 * Invalidate cache entries matching a pattern.
 * @param {string|RegExp} pattern - Event name prefix or regex to match against cache keys
 * @returns {number} Number of entries invalidated
 *
 * @example
 * // Invalidate all cache entries for "search" handler
 * window.djust.invalidateCache('search');
 *
 * @example
 * // Invalidate using regex pattern
 * window.djust.invalidateCache(/^user_/);
 */
function invalidateCache(pattern) {
    let count = 0;
    const isRegex = pattern instanceof RegExp;

    for (const key of resultCache.keys()) {
        const matches = isRegex ? pattern.test(key) : key.startsWith(pattern);
        if (matches) {
            resultCache.delete(key);
            count++;
        }
    }

    if (globalThis.djustDebug) {
        djLog(`[LiveView:cache] Invalidated ${count} entries matching: ${pattern}`);
    }

    return count;
}

// Expose cache invalidation API under djust namespace
window.djust.clearCache = clearCache;
window.djust.invalidateCache = invalidateCache;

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
window.djust._pushTickBuffer = function(data, transport) {
    bufferServerUpdate(transport || _pendingEventOwners.values().next().value || liveViewWS, data);
};
