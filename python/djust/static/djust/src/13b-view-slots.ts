import { _morphPrerenderedMount, _runInsertedScripts, _warnDeadScripts, liveViewWS } from './03-websocket.ts';
import {
    _activeSlot,
    _mountedSlots,
    _slotVersions,
    clientVdomVersion,
    setActiveSlot,
    setClientVdomVersion,
} from './04-cache.ts';
import { installAdditionalMountEventConfig } from './05-handler-rate-limit.ts';
import { _installParameterContracts } from './08-event-parsing.ts';
import { installDelegatedListeners, reinitAfterDOMUpdate } from './09-event-binding.ts';
import { teardownPollsIn } from './12-vdom-patch.ts';


// ============================================================================
// Views mounted beside the page view (#3252)
// ============================================================================
//
// A page can hold an eager LiveView, `dj-lazy` views that hydrate later, and
// the views of a `mount_batch`. They share one socket. The page view keeps the
// socket's own state: `clientVdomVersion`, `getLiveViewRoot()`, and every frame
// that names no view. Every other view is a SLOT: the server addresses its
// frames with the `target_id` of its container
// (`[dj-view][data-djust-target="<id>"]`), the client addresses its events and
// recovery requests the same way, and each slot keeps its own VDOM version.
//
// A frame for a slot is applied by the code that applies the page view's
// frames, run in the slot's CONTEXT: `withSlot` points `getLiveViewRoot()` and
// `applyPatches()` at the slot's container and swaps `clientVdomVersion` for
// the slot's. Frames are handled one at a time (`handleMessage` serializes
// them, and a buffered server push is replayed under the context of its own
// frame), so no other frame observes the swap.

// The state lives in 04-cache.ts, beside `clientVdomVersion`, so every module
// that reads it (getLiveViewRoot, applyPatches) is initialized after it:
// `_activeSlot`, `_slotVersions`, `_mountedSlots`.

// The frames the server addresses to a slot with ``target_id``. The others
// (errors, upload progress, ...) do not depend on a view's container, and a
// `render` frame's effects are page-level (handleSlotFrame).
export const _SLOT_FRAME_TYPES = new Set([
    'mount', 'render', 'html_recovery', 'child_update', 'sticky_update',
]);

// Slots that have had a mount and are still around, kept across a reconnect (a
// reconnect re-mounts them over their existing container). Dropped with the
// slot (forgetSlot / clearSlots), so a container inserted later under the same
// id mounts as new.
const _slotsMountedBefore = new Set();

function _slotSelector(targetId: string) {
    const escaped = (typeof CSS !== 'undefined' && typeof CSS.escape === 'function')
        ? CSS.escape(targetId)
        : String(targetId).replace(/([^A-Za-z0-9_-])/g, '\\$1');
    return '[dj-view][data-djust-target="' + escaped + '"]';
}

/** The container of the slot `targetId`, or null. */
export function slotContainer(targetId: string) {
    if (typeof targetId !== 'string' || !targetId) return null;
    return document.querySelector(_slotSelector(targetId));
}

/**
 * The slot an element belongs to: the address of its nearest
 * `[dj-view][data-djust-target]` ancestor, whether or not a view is mounted
 * there now. Null for the page view. An event from inside a slot is addressed
 * to it with this; if its view was unmounted, the server refuses the address,
 * where leaving it off would run the event on the page view.
 */
export function slotIdFor(element: HTMLElement | null) {
    if (!element || typeof element.closest !== 'function') return null;
    const container = element.closest('[dj-view][data-djust-target]');
    const id = container && container.getAttribute('data-djust-target');
    return id || null;
}

/**
 * Record on event `params` the slot `element` lives in, so `handleEvent` sends
 * the event to that view (`_slotId`, stripped before it goes on the wire). The
 * bindings that pass no `_targetElement` (input, blur, poll, model, ...) use
 * this: without it the event would run on the page view. No-op for an element
 * of the page view. Returns `params`.
 */
export function markSlotOf(params: Params, element: HTMLElement) {
    const id = slotIdFor(element);
    if (id) params._slotId = id;
    return params;
}

/** `{target_id}` while addressing a slot, else `{}`: spread into outbound frames. */
export function slotFrameFields(targetId: string) {
    return targetId ? { target_id: targetId } : {};
}

export function registerSlot(targetId: string, viewPath: string, version: number | null) {
    // `socket`: the connection the view was asked for on, see remountSlots().
    _mountedSlots.set(targetId, { viewPath: viewPath, socket: liveViewWS && liveViewWS.ws });
    _slotVersions.set(targetId, typeof version === 'number' ? version : null);
    watchSlotContainers();
}

// A container that leaves the document takes its view with it: the server is
// told, so the view's groups, presence, tick and uploads go (and its place in
// the connection's cap is freed). A mistaken unmount is a dead view, so a
// container is given time to come back first: a morph or a view transition can
// detach a container and put it (or a fresh element with its address) back a
// moment later. A container missing at one check is unmounted only if it is
// still missing at the next, a grace period later.
let _slotWatcher: MutationObserver | null = null;
let _slotSweepTimer: number | null = null;
const SLOT_SWEEP_DELAY_MS = 100;
const SLOT_UNMOUNT_GRACE_MS = 1000;

function _missingSlots() {
    return Array.from(_mountedSlots.keys()).filter((id) => !slotContainer(id));
}

function _sweepSlotContainers() {
    _slotSweepTimer = null;
    const missing = _missingSlots();
    if (missing.length) {
        _slotSweepTimer = setTimeout(() => _confirmSlotRemoval(missing), SLOT_UNMOUNT_GRACE_MS);
        return;
    }
    _stopWatchingIfIdle();
}

function _confirmSlotRemoval(candidates: any) {
    _slotSweepTimer = null;
    const instance = window.djust && window.djust.liveViewInstance;
    for (const id of candidates) {
        if (!_mountedSlots.has(id) || slotContainer(id)) continue;
        if (instance && typeof instance.unmountView === 'function') {
            instance.unmountView(id);
        } else {
            forgetSlot(id);
        }
    }
    // A container removed while this one's grace period ran was not a
    // candidate, and the observer does not schedule a sweep while a timer is
    // pending. Sweep again, or it stays mounted until the next DOM mutation
    // anywhere on the page (#3335). One pending timer at a time.
    if (_slotSweepTimer === null && _missingSlots().length) {
        _slotSweepTimer = setTimeout(_sweepSlotContainers, SLOT_SWEEP_DELAY_MS);
        return;
    }
    _stopWatchingIfIdle();
}

function _stopWatchingIfIdle() {
    if (_mountedSlots.size === 0 && _slotWatcher) {
        _slotWatcher.disconnect();
        _slotWatcher = null;
    }
}

function watchSlotContainers() {
    if (_slotWatcher || typeof MutationObserver !== 'function' || !document.documentElement) return;
    _slotWatcher = new MutationObserver(() => {
        if (_slotSweepTimer === null) _slotSweepTimer = setTimeout(_sweepSlotContainers, SLOT_SWEEP_DELAY_MS);
    });
    _slotWatcher.observe(document.documentElement, { childList: true, subtree: true });
}

export function forgetSlot(targetId: string) {
    // Gone for good, not reconnecting: a container later inserted under the same
    // id is a first mount again (it restores its draft).
    _slotsMountedBefore.delete(targetId);
    _mountedSlots.delete(targetId);
    _slotVersions.delete(targetId);
}

/** Forget every slot (the page is replaced, or the socket is gone). */
export function clearSlots() {
    _slotsMountedBefore.clear();
    _mountedSlots.clear();
    _slotVersions.clear();
    setActiveSlot(null);
}

/**
 * Run `fn(root)` in the context of the slot `targetId`: `getLiveViewRoot()` and
 * `applyPatches()` use its container and `clientVdomVersion` is the slot's.
 * Resolves to `undefined` without running `fn` when the slot has no container
 * (the page replaced it, or it was never hydrated).
 */
export async function withSlot(targetId: string, fn: (...args: any[]) => any) {
    const root = slotContainer(targetId);
    if (!root) return undefined;
    const outerSlot = _activeSlot;
    const outerVersion = clientVdomVersion;
    setActiveSlot({ id: targetId, root: root, viewPath: root.getAttribute('dj-view') });
    setClientVdomVersion(_slotVersions.has(targetId) ? _slotVersions.get(targetId) : null);
    try {
        return await fn(root);
    } finally {
        _slotVersions.set(targetId, clientVdomVersion);
        setActiveSlot(outerSlot);
        setClientVdomVersion(outerVersion);
    }
}

/**
 * Install the delegated event listeners on a slot's container, unless an
 * enclosing view's already cover it (installing here too would send every
 * event twice).
 */
export function installSlotListeners(container: HTMLElement) {
    if (!container || typeof installDelegatedListeners !== 'function') return;
    const outer = container.parentElement &&
        container.parentElement.closest('[dj-view]:not([dj-sticky-root]):not([data-djust-embedded])');
    if (outer) return;
    installDelegatedListeners(container);
}

/**
 * Apply a slot's `mount` reply, or one entry of a `mount_batch` reply.
 *
 * The slot's container takes the server's HTML (morphed against the
 * pre-rendered content when it had some, so per-connection state reaches the
 * page), the slot starts its own VDOM cursor at the mount's version, and its
 * handler / cache / parameter configuration is added beside the page view's
 * without resetting it.
 *
 * @param {Object} transport  The LiveViewWebSocket the frame arrived on.
 * @param {Object} data       The mount frame, or a `mount_batch` entry.
 * @param {Object} [options]  `{html}`: `'replace'` (default) sets the
 *                            container's content, `'morph'` reconciles its
 *                            existing content, `'none'` leaves it (the caller
 *                            already applied it).
 * @returns {boolean} whether the slot's container was found.
 */
export function applySlotMount(transport: EventOwner, data: Params, options: Params = {}): boolean {
    const container = slotContainer(data.target_id);
    if (!container) {
        if (globalThis.djustDebug) {
            console.warn('[LiveView] mount: target not found: %s', String(data.target_id));
        }
        return false;
    }
    // A slot's draft is restored by its first mount only: a later one (the
    // server re-mounting every view after a reconnect) keeps the server's values.
    const mountedBefore = _slotsMountedBefore.has(data.target_id);
    _slotsMountedBefore.add(data.target_id);
    registerSlot(data.target_id, data.view || container.getAttribute('dj-view'), data.version);
    installAdditionalMountEventConfig(data);
    if (typeof data.view === 'string' && data.view) {
        // The page view keeps its own contracts: a slot adds its view's
        // beside them (a reset here would drop the page view's).
        _installParameterContracts(transport, data.parameter_contracts, data.view, false);
        const order = transport._parameterContractFrames && transport._parameterContractFrames.get(data);
        if (order !== undefined && transport._parameterContractApplied) {
            transport._parameterContractApplied.set(data.view, order);
        }
    }
    if (data.upload_configs && window.djust.uploads) {
        window.djust.uploads.setConfigs(data.upload_configs);
    }
    const htmlMode = options.html || 'replace';
    if (typeof data.html === 'string' && htmlMode !== 'none') {
        if (htmlMode === 'morph' && data.has_ids === true) {
            _morphPrerenderedMount(container, data.html, undefined, !mountedBefore, data.owned_children);
        } else {
            // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
            teardownPollsIn(container, true);
            container.innerHTML = data.html;
            _runInsertedScripts(container);
            _warnDeadScripts(container);
        }
    }
    installSlotListeners(container);
    reinitAfterDOMUpdate(container);
    window.djust._mountReady = true;
    return true;
}

// The words a refused view's container shows. The server names a reason, never
// text: the application can restyle the container (`[data-djust-refused]`) or
// replace the content from the `djust:view-refused` event.
const _REFUSAL_TEXT = new Map([
    ['login_required', 'Sign in to see this.'],
    ['permission_denied', 'You do not have access to this.'],
    ['redirect', 'This is not available here.'],
]);
const _REFUSAL_LINK_TEXT = new Map([
    ['login_required', 'Sign in'],
    ['redirect', 'Continue'],
]);

/**
 * Show a refused view in its own container (#3252).
 *
 * A view mounted beside the page view that the user may not see answers with a
 * `view_refused` frame addressed to its container. Only that container changes:
 * the page view, the other views and the page's URL are untouched (no
 * navigation, whatever sign-in URL the frame names; that URL becomes a link the
 * user may follow). The view is forgotten, so a reconnect does not mount it
 * again, and the event `djust:view-refused` tells the application, which may
 * replace the default content.
 *
 * @param {Object} data  The `view_refused` frame, or an entry of a `mount_batch`
 *                       reply's `refused[]`: `{target_id, reason, code, to?, view?}`.
 * @returns {boolean} whether the view's container was found.
 */
export function applyViewRefusal(data: Params): boolean {
    const targetId = data && data.target_id;
    if (typeof targetId !== 'string' || !targetId) {
        // A batch entry that named no container: nowhere to show it.
        if (globalThis.djustDebug) console.warn('[LiveView] view refused with no target: %o', data);
        return false;
    }
    const container = slotContainer(targetId);
    forgetSlot(targetId);
    if (!container) return false;
    const reason = _REFUSAL_TEXT.has(data.reason) ? data.reason : 'permission_denied';
    const target = typeof data.to === 'string' && window.djust.safeNavigationTarget
        ? window.djust.safeNavigationTarget(data.to) : null;

    container.setAttribute('data-djust-refused', reason);
    container.removeAttribute('dj-cloak');
    container.textContent = '';
    const box = document.createElement('div');
    box.className = 'dj-view-refused';
    box.setAttribute('role', 'alert');
    const text = document.createElement('p');
    text.textContent = _REFUSAL_TEXT.get(reason)!;
    box.appendChild(text);
    if (target && _REFUSAL_LINK_TEXT.has(reason)) {
        const link = document.createElement('a');
        link.setAttribute('href', target);
        link.textContent = _REFUSAL_LINK_TEXT.get(reason)!;
        box.appendChild(link);
    }
    container.appendChild(box);
    window.dispatchEvent(new CustomEvent('djust:view-refused', {
        detail: {
            targetId: targetId,
            view: typeof data.view === 'string' ? data.view : container.getAttribute('dj-view'),
            reason: reason,
            code: typeof data.code === 'string' ? data.code : 'permission_denied',
            to: target,
            container: container,
        },
    }));
    return true;
}

window.djust._markSlotOf = markSlotOf;
window.djust.viewSlots = {
    contextOf: () => _activeSlot,
    container: slotContainer,
    idFor: slotIdFor,
    mounted: () => Array.from(_mountedSlots.keys()),
    version: (targetId: string) => (_slotVersions.has(targetId) ? _slotVersions.get(targetId) : null),
    withSlot: withSlot,
    clear: clearSlots,
    refuse: applyViewRefusal,
};
