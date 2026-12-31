import { djustQueryParams, djustTabId } from './00b-core-constants.ts';
import {
    _releaseControls,
    applyEmbeddedUpdate,
    clearOptimisticPending,
    stripClientOwnedFrameFlags,
} from './02-response-handler.ts';
import {
    _PROTOCOL_VERBS,
    _SERVER_TURN_SOURCES,
    applyRenderFrame,
    dispatchCommonFrame,
    handleSlotFrame,
    protocolMismatch,
    routeInboundFrame,
    settleRateLimitedEvent,
} from './02c-frame-dispatch.ts';
import {
    _mountedSlots,
    _pendingEventOwners,
    _pendingEventRefs,
    _slotVersions,
    _tickBuffer,
    bufferServerUpdate,
    cancelEventRequests,
    clientVdomVersion,
    eventErrorOutcome,
    flushServerUpdates,
    hasHeldServerUpdates,
    hasPendingEventRequests,
    optimisticUpdates,
    pendingEvents,
    registerEventRequest,
    setClientVdomVersion,
    takeServerUpdates,
} from './04-cache.ts';
import {
    cancelPendingRateLimits,
    flushPendingRateLimits,
    installAdditionalMountEventConfig,
    installMountEventConfig,
} from './05-handler-rate-limit.ts';
import {
    _installParameterContracts,
    _recordParameterContractFrame,
    _refreshRenderParameterContracts,
} from './08-event-parsing.ts';
import { getLiveViewRoot, reinitAfterDOMUpdate } from './09-event-binding.ts';
import { globalLoadingManager } from './10-loading-states.ts';
import { _mountRenderToken } from './11-event-handler.ts';
import {
    _parseRootFrameHtml,
    _parseRootHtmlLive,
    _stampDjIds,
    _withOwnedChildMount,
    applyRootPoll,
    isForeignBodyChild,
    markBodyStamped,
    morphChildren,
    pageRootIsBody,
    replaceContainerHtml,
    teardownPollsIn,
} from './12-vdom-patch.ts';
import {
    applySlotMount,
    applyViewRefusal,
    clearSlots,
    forgetSlot,
    slotContainer,
    slotFrameFields,
    slotIdFor,
} from './13b-view-slots.ts';
import { notifyHooksDisconnected, notifyHooksReconnected } from './19-hooks.ts';


// ============================================================================
// WebSocket LiveView Client
// ============================================================================

/**
 * #4425: the longest a page action waits for the first mount reply before it
 * falls back to HTTP. Long enough for a slow mount over a working socket;
 * short enough that a mount that never answers does not swallow a submit.
 */
export const PAGE_MOUNT_HOLD_MS = 10000;

/**
 * The page-mount hold, shared by both socket transports (#4425, #4434): the
 * WebSocket and the SSE stream hold page actions from the moment they start
 * connecting until their page mount is applied, so an HTTP write cannot be
 * overwritten on screen by the older mount HTML. One implementation, mixed
 * into both classes, so the two cannot drift (#1646).
 */
export const _pageMountHold: PageMountHold = {
    /** Start holding page actions; a no-op while a hold is already pending. */
    _beginPageMount() {
        if (!this.pendingPageMount) {
            this.pendingPageMount = new Promise(resolve => { this._resolvePageMount = resolve; });
        }
    },

    /**
     * The promise a page action awaits before it is sent, or null when no
     * page mount is pending. It resolves true to send (over the transport, or
     * HTTP when it cannot carry it) and false to drop the action. The first
     * waiter arms a PAGE_MOUNT_HOLD_MS bound: a mount that never answers
     * releases every held action to the HTTP fallback once (#4425).
     */
    waitForPageMount() {
        if (!this.pendingPageMount) return null;
        if (!this._pageMountTimer) {
            this._pageMountTimer = setTimeout(() => {
                this._pageMountTimer = null;
                this._finishPageMount(true);
            }, PAGE_MOUNT_HOLD_MS);
        }
        return this.pendingPageMount;
    },

    /** Release held actions: `deliver` true sends them, false drops them. */
    _finishPageMount(deliver: boolean) {
        if (this._pageMountTimer) {
            clearTimeout(this._pageMountTimer);
            this._pageMountTimer = null;
        }
        // Resolving twice is impossible: the resolver is dropped here, so a
        // late mount after a timeout or close cannot send an action again.
        this._resolvePageMount?.(deliver);
        this._resolvePageMount = null;
        this.pendingPageMount = null;
    },
};

/**
 * #2632: the PAGE-LEVEL LiveView container.
 *
 * `{% live_render %}` emits a VALUELESS `dj-view` on sticky roots
 * (`dj-sticky-root`) and embedded children (`data-djust-embedded`), and
 * `[dj-view]` matches attribute PRESENCE — so a bare
 * presence-only lookup returns whichever comes first in document
 * order. When an embedded/sticky root precedes the real page container,
 * `autoMount` read `getAttribute('dj-view') === ""` and refused the mount
 * with "Container found but no view path specified" against a correct
 * template. Two of the three page-container lookups in this module already
 * excluded sticky roots and the third did not (#1646 drift); all three now
 * go through this ONE helper. Returns null when no page container exists —
 * callers decide their own fallback.
 *
 * @returns {Element|null}
 */
export function findPageViewContainer(): Element|null {
    // Not a view that hydrates beside the page view (`dj-lazy`, or mounted at a
    // `data-djust-target`, #3252): it is not the page.
    return document.querySelector(
        '[dj-view]:not(html):not(head):not([dj-sticky-root]):not([data-djust-embedded]):not([dj-lazy]):not([data-djust-target])');
}

/**
 * #1813 (a): id-keyed reconciliation pass run AFTER the #1610 prerender
 * `skipMountHtml` morph. Embedded-view wrappers
 * (`<div dj-view [dj-sticky-view dj-sticky-root] data-djust-embedded="<id>">`)
 * carry NO `id`, so morphChildren can only align them positionally
 * (Strategy 2). When a preceding sibling count diverges, the wrapper never
 * aligns → morphElement never runs on it → the server's `dj-id` is never
 * copied onto the live wrapper. The very next parent patch that targets the
 * wrapper by `dj-id` then misses and falls back to a positional path that
 * breaks once the child subtree drifts, triggering html_recovery.
 *
 * This pass matches each server-side wrapper to the LIVE wrapper by its
 * STABLE `data-djust-embedded` value (the same selector 45-child-view.ts
 * uses) — independent of sibling position — and copies the server `dj-id`
 * onto it. Safe and idempotent: it only sets `dj-id` when the server side
 * has one and only when the live value differs.
 *
 * @param {Element} liveContainer  - the morphed live DOM container
 * @param {Element} serverTemplate - the <div> holding the parsed server HTML
 */
function _stampEmbeddedWrapperDjIds(liveContainer: Element, serverTemplate: Element) {
    if (!liveContainer || !serverTemplate) return;
    const _esc = (globalThis.CSS && typeof CSS.escape === 'function')
        ? (v: any) => CSS.escape(v)
        : (v: any) => String(v).replace(/([^A-Za-z0-9_-])/g, '\\$1');
    let serverWrappers;
    try {
        serverWrappers = serverTemplate.querySelectorAll('[data-djust-embedded], [dj-sticky-view]');
    } catch (_err) {
        return;
    }
    for (const serverWrapper of serverWrappers) {
        const embeddedId = serverWrapper.getAttribute('data-djust-embedded');
        if (!embeddedId) continue;
        const serverDjId = serverWrapper.getAttribute('dj-id');
        if (!serverDjId) continue;
        let liveWrapper;
        try {
            liveWrapper = liveContainer.querySelector(
                '[dj-view][data-djust-embedded="' + _esc(embeddedId) + '"]'
            );
        } catch (_err) {
            continue;
        }
        if (liveWrapper && liveWrapper.getAttribute('dj-id') !== serverDjId) {
            liveWrapper.setAttribute('dj-id', serverDjId);
        }
    }
}

/**
 * The scripts inside `container`. For a `<body>` root (#3302) the scripts of
 * its foreign children (djust's own client scripts, extension nodes) are not
 * the view's: they ran when the page loaded and must not run again.
 */
function _containerScripts(container: HTMLElement) {
    const scripts = Array.from(container.querySelectorAll('script'));
    if (container !== document.body || !pageRootIsBody()) return scripts;
    return scripts.filter((el) => {
        let top: Node = el;
        while (top.parentNode && top.parentNode !== document.body) top = top.parentNode;
        return !isForeignBodyChild(top as HTMLElement);
    });
}

/**
 * #1848: re-execute classic <script> tags inside a freshly-mounted/morphed
 * container so inline page JS inside the dj-root actually runs.
 *
 * Both mount paths in the `case 'mount':` handler put server HTML into the
 * DOM in a way the browser treats as NON-executing for <script>: the
 * pre-rendered path morphs via morphChildren (clone+insert of inert nodes),
 * and the non-prerendered path assigns `container.innerHTML = data.html`.
 * Per HTML spec, a <script> inserted by either mechanism is parsed but NOT
 * evaluated — its `addEventListener` never fires, silently (#1848, a 1.0.7
 * regression introduced when #1610 started morphing the prerender DOM).
 *
 * The only DOM operation that makes the browser run an already-in-tree inert
 * <script> is to create a fresh <script> element, copy its attributes +
 * textContent, and replace the inert node. Mirrors how the navigation/
 * bfcache classic-script path keeps page JS alive (#1635/#1650 IIFE wrap).
 *
 * Scope discipline:
 *  - Only CLASSIC scripts run: no `type`, or a recognized JS MIME type.
 *    `type="djust/hook"` (colocated hook definitions) and other custom
 *    types (e.g. `application/json`, `importmap`) are left untouched —
 *    the hook system extracts djust/hook definitions separately.
 *  - Idempotent: each re-created element is marked `data-djust-script-ran`
 *    so a WS reconnect / re-mount on the same DOM does not double-execute.
 *
 * @param {Element} container - the mounted/morphed container to scan.
 */
// Presence before a body mount establishes retention, not execution. Keep
// this distinct from the marker on scripts djust actually reinserted to run.
const _retainedMountScripts = new WeakSet();

export function _runInsertedScripts(container: HTMLElement, retainedBefore?: Set<Element> | null) {
    if (!container || typeof container.querySelectorAll !== 'function') return;
    let scripts;
    try {
        scripts = _containerScripts(container);
    } catch (_err) {
        return;
    }
    for (const old of scripts) {
        // #3302: retain these nodes without executing them. They may have run
        // during parsing OR been inserted inert before the mount.
        if (retainedBefore && retainedBefore.has(old)) {
            _retainedMountScripts.add(old);
            continue;
        }
        if (_retainedMountScripts.has(old)) continue;
        // Only HTML scripts: an SVG or MathML <script> is not re-created as
        // an HTML one (a MathML script never runs in the full render).
        if (old.namespaceURI !== 'http://www.w3.org/1999/xhtml') continue;
        // Skip already-executed scripts (idempotent on reconnect/re-mount)
        // and any djust-managed marker scripts.
        if (old.hasAttribute('data-djust-script-ran')) continue;
        const type = (old.getAttribute('type') || '').trim().toLowerCase();
        // Classic scripts only: empty type or a JS MIME type. Anything else
        // (djust/hook, application/json, importmap, module-worker shims, …)
        // is left untouched.
        const isClassic = type === ''
            || type === 'text/javascript'
            || type === 'application/javascript'
            || type === 'application/ecmascript'
            || type === 'text/ecmascript';
        if (!isClassic) continue;
        const fresh = document.createElement('script');
        for (const attr of old.attributes) {
            fresh.setAttribute(attr.name, attr.value);
        }
        fresh.setAttribute('data-djust-script-ran', '');
        // textContent (not innerHTML) — inline body is plain JS text.
        fresh.textContent = old.textContent;
        // replaceWith inserts the fresh node, which the browser DOES execute.
        old.replaceWith(fresh);
    }
}

/**
 * #2058 (durable #1848 follow-up): DEBUG-mode-only loud detector for classic
 * <script> elements that a DOM morph/patch/innerHTML operation just put into
 * (or is about to put into) the live tree but that the browser will NEVER
 * execute — the #1848 trap ("reload works, navigation doesn't"). Call this
 * immediately after (or, for a not-yet-attached DocumentFragment, right
 * before) any operation that inserts server-authored HTML via `innerHTML`,
 * `morphChildren` (clone+insert), or a `<template>`-parsed fragment — all
 * three are inert-by-spec for `<script>` per the HTML Standard's "prepare
 * the script element" algorithm.
 *
 * Exclusions (deliberately NOT warned):
 *  - Scripts already re-executed by `_runInsertedScripts()` — marked
 *    `data-djust-script-ran` (the mount / `live_redirect` re-execution path
 *    documented above, #1635/#1650 lineage).
 *  - Retained body-mount scripts get an honest unknown-status warning instead:
 *    DOM presence does not establish whether the browser executed them.
 *  - `type="djust/hook"` colocated-hook payload scripts — extracted (never
 *    meant to run as a script) by `extractColocatedHooks()` in
 *    32-colocated-hooks.ts.
 *  - Any other non-classic `type` (`application/json`, `importmap`,
 *    `speculationrules`, `module`, etc.) — data/config scripts, or a script
 *    kind djust does not claim to handle at all, out of scope here.
 *
 * No-op (zero cost) unless `window.DEBUG_MODE` is true — production builds
 * pay nothing but the guard check.
 *
 * @param {Element|DocumentFragment|null} root - the just-mutated subtree.
 */
export function _warnDeadScripts(root: Element|DocumentFragment|null) {
    if (!window.DEBUG_MODE) return;
    if (!root || typeof root.querySelectorAll !== 'function') return;
    let scripts;
    try {
        scripts = _containerScripts(root as HTMLElement);
    } catch (_err) {
        return;
    }
    for (const el of scripts) {
        // Already re-executed by _runInsertedScripts — not dead.
        if (el.hasAttribute('data-djust-script-ran')) continue;
        const type = (el.getAttribute('type') || '').trim().toLowerCase();
        const isClassic = type === ''
            || type === 'text/javascript'
            || type === 'application/javascript'
            || type === 'application/ecmascript'
            || type === 'text/ecmascript';
        // Non-classic types (djust/hook, application/json, importmap, ...)
        // are never expected to auto-execute — not our concern here.
        if (!isClassic) continue;
        const label = el.getAttribute('src')
            || (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 60)
            || '(empty inline script)';
        if (_retainedMountScripts.has(el)) {
            console.warn(
                '[djust] Retained <script> execution status is unknown (%s). ' +
                'It was present before the mount and was not rerun: parser-created scripts ' +
                'may have executed, while innerHTML-created scripts remain inert. ' +
                'Use a {% colocated_hook %} for initialization after DOM updates.',
                label
            );
            continue;
        }
        console.error(
            '[djust] <script> inserted by a DOM morph/patch will NOT execute (%s). ' +
            'Browsers treat innerHTML/morph-inserted <script> tags as inert. ' +
            'Move this JS into a {% colocated_hook %} or a block rendered outside ' +
            'dj-root. See hooks.md ("inline scripts don\'t run after a morph") / #1848.',
            label
        );
    }
}

export function storeSignedSnapshot(data: ServerFrame, primaryViewPath: string | null) {
    // A view mounted beside the page view (#3252) shares the page's route and
    // its view class: its frames must neither replace nor revoke the page
    // view's token. The server ships none for it either.
    if (typeof data.target_id === 'string' && data.target_id) return;
    // Mounts, successful primary-view event acknowledgements and primary-view
    // server-turn frames carry navigation state. Child frames cannot replace
    // it, and error frames may only revoke it.
    // A primary-view error frame may carry a null revocation (a turn whose
    // explicit save failed withholds its success frame, ADR-038 E3). It can
    // only remove the cached token, never store one.
    const revocation = data.type === 'error' && data.view === primaryViewPath &&
        data.state_snapshot_signed === null;
    // Server-originated turns (background results, ticks, pushes, NOTIFY)
    // commit declared state and carry the refreshed token for the primary
    // view, like event acknowledgements (ADR-038 E3). Child frames never do.
    // (An embedded child's frame, `view_id`, is never the page view's.)
    const primaryRender = data.type === 'render' && data.view_id === undefined &&
        data.view === primaryViewPath;
    const serverTurn = primaryRender && ['async', 'tick', 'broadcast'].includes(data.source!) &&
        (Array.isArray(data.patches) || typeof data.html === 'string');
    const eligible = revocation || serverTurn || data.type === 'mount' ||
        (primaryRender && data.source === 'event');
    if (!eligible || typeof data.view !== 'string' || !data.view ||
        ['__proto__', 'constructor', 'prototype'].includes(data.view)) return;
    // #4164: the turn serial of the state this frame shows. A reconnect sends
    // it back, so the server can tell when it restored an older state.
    if (!revocation && Number.isInteger(data.state_serial) && data.state_serial >= 0) {
        if (!window.djust._stateSerial) window.djust._stateSerial = Object.create(null);
        window.djust._stateSerial[data.view] = data.state_serial;
    }
    const token = data.state_snapshot_signed;
    // Cache invalidation sentinel, not a comparison of authentication secrets.
    // eslint-disable-next-line security/detect-possible-timing-attacks
    if (token === null) {
        if (window.djust._clientState) delete window.djust._clientState[data.view];
    } else if (typeof token === 'string' && token) {
        if (!window.djust._clientState) window.djust._clientState = Object.create(null);
        // Opaque signed plaintext: echo verbatim, never parse/re-serialize.
        window.djust._clientState[data.view] = token;
    }
}

// #3988: the token a reconnecting page view sends back with its mount frame.
//
// `storeSignedSnapshot` keeps the newest signed token for the page view, and
// until now only navigation echoed it (18-navigation.ts), so a
// `state(persist="client")` field reset on an ordinary reconnect: the server
// restores only from a token the mount frame carries. The token is opaque and
// echoed verbatim; the server validates its signature, age and binding, and
// ignores one it does not accept. Shared by the WebSocket and SSE mounts (#1646).
// Only a reconnect sends it: a first mount has no earlier state to bring back.
// #4164: the turn serial a reconnecting page view sends with its mount frame
// (the last one a frame showed it), or null on a first mount.
export function reconnectStateSerial(viewPath: string) {
    if (!(window.djust && window.djust._isReconnect)) return null;
    const serials = window.djust._stateSerial;
    if (!serials || typeof viewPath !== 'string' || !viewPath ||
        !Object.prototype.hasOwnProperty.call(serials, viewPath)) return null;
    // eslint-disable-next-line security/detect-object-injection
    const serial = serials[viewPath];
    return Number.isInteger(serial) && serial > 0 ? serial : null;
}

export function reconnectStateSnapshot(viewPath: string) {
    if (!(window.djust && window.djust._isReconnect)) return null;
    const bag = window.djust._clientState;
    if (!bag || typeof viewPath !== 'string' || !viewPath ||
        !Object.prototype.hasOwnProperty.call(bag, viewPath)) return null;
    // eslint-disable-next-line security/detect-object-injection
    const token = bag[viewPath];
    if (typeof token !== 'string' || !token) return null;
    return { view_slug: viewPath, state_json: token };
}

// #1610: morph the HTTP-prerendered DOM against a mount frame's HTML, so
// mount-context state (per-connection values, and ADR-034's per-instance
// component identities) reaches the page. Shared by the WebSocket and SSE
// mount paths (#1646: one path, not two).
export function _morphPrerenderedMount(container: HTMLElement, html: string, formRecoverySnapshot: any, restoreDraft: boolean | undefined, ownedChildren: any) {
    // Parsed as the page parses the container's children: an SVG / MathML
    // root keeps its children SVG / MathML (_parseRootHtmlLive).
    const temp = _parseRootHtmlLive(html, container);
    // #3302: scripts retained from the body must not be rerun. DOM presence
    // alone cannot distinguish parser-executed scripts from inert ones.
    const retainedBefore = (container === document.body && pageRootIsBody())
        ? new Set(_containerScripts(container)) : null;
    _withOwnedChildMount(ownedChildren, () => morphChildren(container, temp));
    if (retainedBefore) markBodyStamped();
    // The morph resets form fields to the server's values; put a saved draft
    // back into this container before form recovery, which restores what the
    // user had typed (#3351). Only a FIRST mount does: a reconnect's mount
    // keeps the server's values, and recovery brings back what was typed.
    // `restoreDraft` is the caller's answer for this mount (a view slot knows
    // whether it mounted before); without one, the page view's own flag, which
    // is set for exactly the page mount a reconnect makes.
    if (restoreDraft === undefined ? !window.djust._isReconnect : restoreDraft) {
        window.djust._drafts?.restore(container);
    }
    if (formRecoverySnapshot) window.djust._restoreFormRecovery(formRecoverySnapshot);
    // #1813 (a): embedded-view wrappers carry NO `id`, so morphChildren can
    // only align them positionally. Reconcile them by the stable
    // `data-djust-embedded` value and copy the server's dj-id onto the live
    // wrapper, or the first parent patch misses it.
    _stampEmbeddedWrapperDjIds(container, temp);
    // #1848: morphChildren re-creates inline <script> nodes inert. Re-run
    // classic page scripts inside the dj-root so their init runs on mount.
    _runInsertedScripts(container, retainedBefore);
    // #2058: anything _runInsertedScripts() didn't re-execute gets a loud
    // DEBUG-mode warning instead of silently staying dead.
    _warnDeadScripts(container);
}

/** Members added from outside the class, next to its own. */
export interface LiveViewWebSocket extends PageMountHold {
    eventSource?: undefined;
    httpOnly?: boolean;
    transportName?: string;
    sendTeardownEvent?: any;
    _parameterManifest?: any;
    _parameterManifests?: any;
}

export class LiveViewWebSocket {
    declare ws: WebSocket | null;
    declare sessionId: string | null;
    declare reconnectAttempts: number;
    declare maxReconnectAttempts: number;
    declare reconnectDelay: number;
    declare minReconnectDelay: number;
    declare maxReconnectDelayMs: number;
    declare viewMounted: boolean;
    declare enabled: boolean;
    declare _intentionalDisconnect: boolean;
    declare lastEventName: string | null;
    declare lastTriggerElement: Element | null;
    declare onTransportFailed: (() => void) | null;
    declare stats: TransportStats;
    declare _parameterContracts: Map<any, any>;
    declare _parameterContractApplied: Map<any, any>;
    declare _parameterContractHeld: Map<any, any>;
    declare _parameterContractFrames: WeakMap<any, any>;
    declare _parameterContractSequence: number;
    declare heartbeatInterval: number | null;
    declare vdomVersion: number | null;
    declare _wsRootFallbackPending: boolean | undefined;
    declare _wsRootAdopted: boolean | undefined;
    declare _lastRefusalCode: any;
    declare _protocolReloadSocket: any;
    declare _wsPathFallbackTried: boolean | undefined;
    declare _reconnectTimer: number | undefined;
    declare _simReleaseAt: any;
    declare _simQueue: any;
    declare _simTimer: number | null | undefined;
    declare _inflight: any;
    declare maxMessageSize: number | undefined;
    declare uploadLimits: { rate: any; burst: any; };
    declare skipMountHtml: boolean;
    declare primaryViewPath: string | null;
    declare _rateLimitToast: HTMLDivElement | null;

    constructor() {
        this.ws = null;
        this.sessionId = null;
        this.reconnectAttempts = 0;
        this.maxReconnectAttempts = 10;
        this.reconnectDelay = 1000;
        this.minReconnectDelay = 500;
        this.maxReconnectDelayMs = 30000;
        this.viewMounted = false;
        this.enabled = true;  // Can be disabled to use HTTP fallback
        this._intentionalDisconnect = false;  // Set by disconnect() to suppress error overlay
        this.lastEventName = null;  // Phase 5: Track last event for loading state
        this.lastTriggerElement = null;  // Phase 5: Track trigger element for scoped loading
        // Optional callback invoked when all reconnect attempts are exhausted.
        // If set, it is called instead of _showConnectionErrorOverlay(), allowing
        // 14-init.ts to switch to the SSE fallback transport.
        this.onTransportFailed = null;

        // WebSocket statistics tracking (Phase 2.1: WebSocket Inspector)
        this.stats = {
            sent: 0,           // Total messages sent
            received: 0,       // Total messages received
            sentBytes: 0,      // Total bytes sent
            receivedBytes: 0,  // Total bytes received
            reconnections: 0,  // Number of reconnections
            messages: [],      // Recent message history (last 50)
            connectedAt: null, // Timestamp of current connection
        };
    }

    /**
     * Cleanly disconnect the WebSocket for TurboNav navigation
     */
    disconnect() {
        this._parameterContracts = new Map();
        this._parameterContractApplied = new Map();
        this._parameterContractHeld = new Map();
        this._parameterContractFrames = new WeakMap();
        this._parameterContractSequence = 0;
        // TurboNav may already have replaced the URL/DOM. Cancel immediately,
        // before a delayed close callback could send old-view edits to the new URL.
        cancelPendingRateLimits();
        if (globalThis.djustDebug) console.log('[LiveView] Disconnecting for navigation...');

        // Stop heartbeat
        if (this.heartbeatInterval) {
            clearInterval(this.heartbeatInterval);
            this.heartbeatInterval = null;
            if (globalThis.djustDebug) console.log('[LiveView] Heartbeat stopped');
        }

        // Mark as intentional so onclose doesn't show error overlay
        this._intentionalDisconnect = true;
        // Clear reconnect attempts so we don't auto-reconnect
        this.reconnectAttempts = this.maxReconnectAttempts;
        // ...nor by a backoff timer already armed: this instance is discarded,
        // and its socket would mount the new page's view a second time.
        clearTimeout(this._reconnectTimer);

        this._finishPageMount(false);
        window.djust.uploads?.connectionLost?.(this, true);
        // Close WebSocket if open. For CONNECTING state, just null the
        // reference — calling close() on a CONNECTING socket triggers a
        // noisy "closed before established" error in the console (#732).
        if (this.ws) {
            if (this.ws.readyState === WebSocket.OPEN) {
                this.ws.close();
                if (globalThis.djustDebug) console.log('[LiveView] WebSocket closed');
            } else if (this.ws.readyState === WebSocket.CONNECTING) {
                // Let the connection attempt complete and fail silently
                // (onerror handler checks _intentionalDisconnect)
                if (globalThis.djustDebug) console.log('[LiveView] WebSocket still connecting — will close on connect');
            }
        }

        this.ws = null;
        this.sessionId = null;
        this.viewMounted = false;
        this.vdomVersion = null;
        this.stats.connectedAt = null; // Reset connection timestamp

        // Remove connection state CSS classes on intentional disconnect
        document.body.classList.remove('dj-connected');
        document.body.classList.remove('dj-disconnected');

        // Clear reconnection UI state
        document.body.removeAttribute('data-dj-reconnect-attempt');
        document.body.style.removeProperty('--dj-reconnect-attempt');
        this._removeReconnectBanner();

        // Event sequencing (#560): clear pending event state
        cancelEventRequests(this);
        takeServerUpdates(this);
    }

    connect(url: any = null) {
        if (!this.enabled) return;

        // Guard: prevent duplicate connections
        if (this.ws && (this.ws.readyState === WebSocket.CONNECTING || this.ws.readyState === WebSocket.OPEN)) {
            if (globalThis.djustDebug) console.log('[LiveView] WebSocket already connected or connecting, skipping');
            return;
        }

        // #3186: true when the URL came from djust.wsPath rather than a caller.
        let derivedUrl = false;
        const rootUrl = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws/live/`;
        // #3186: this attempt is the one provisional try at the host root
        // (see onclose). It is adopted only if it opens.
        const rootFallback = this._wsRootFallbackPending === true;
        this._wsRootFallbackPending = false;
        if (!url) {
            // #3186: honor the script prefix ({% djust_client_config %} emits
            // <meta name="djust-ws-path">); falls back to /ws/live/.
            derivedUrl = true;
            if (rootFallback || this._wsRootAdopted) {
                url = rootUrl;
            } else if (window.djust && typeof window.djust.wsUrl === 'function') {
                url = window.djust.wsUrl();
            } else {
                url = rootUrl;
            }
        }

        if (globalThis.djustDebug) console.log('[LiveView] Connecting to WebSocket:', url);
        // #4426: an old tab resets its retry budget on every successful
        // handshake. A refreshed client can bypass the legacy cooldown.
        // Preserve caller-supplied URLs (which may be signed) verbatim.
        let socketUrl = url;
        if (derivedUrl) {
            const endpoint = new URL(url);
            endpoint.searchParams.set('protocol', window.djust.PROTOCOL as unknown as string);
            socketUrl = endpoint.href;
        }
        this.ws = new WebSocket(socketUrl);
        const socket = this.ws;
        // #4425: hold page actions from the first connection attempt, not only
        // once the socket opens. An action sent over HTTP while the socket is
        // still connecting races the mount that follows. `onclose` releases
        // the hold to the HTTP fallback if this attempt fails.
        if (findPageViewContainer()?.getAttribute('dj-view')) this._beginPageMount();

        this.ws.onopen = (_event) => {
            // Discarded by a navigation while it was still connecting: the page
            // has another socket now, or none.
            if (this.ws !== socket) {
                socket.close();
                return;
            }
            if (globalThis.djustDebug) console.log('[LiveView] WebSocket connected');
            if (rootFallback && !this._wsRootAdopted) {
                // #3186: the host root answered where the prefixed path did not,
                // so this page keeps using it (djust.wsPath itself is unchanged).
                this._wsRootAdopted = true;
                console.warn(
                    '[LiveView] Connected at the host-root /ws/live/ after %s failed; this page '
                    + 'keeps using it. Route <prefix>/ws/live/ to djust, or set DJUST_WS_PATH '
                    + '= "/ws/live/" (#3186).',
                    window.djust && window.djust.wsPath
                );
            }
            this.reconnectAttempts = 0;
            this._intentionalDisconnect = false;

            // Connection state CSS classes
            document.body.classList.add('dj-connected');
            document.body.classList.remove('dj-disconnected');

            // Clear reconnection UI state
            document.body.removeAttribute('data-dj-reconnect-attempt');
            document.body.style.removeProperty('--dj-reconnect-attempt');
            this._removeReconnectBanner();

            // Hooks that got disconnected() get reconnected() on ANY open, the
            // first one included: a failed first handshake or a socket that
            // dropped before a navigation reset connectedAt still left them
            // offline (#3656). A no-op for hooks that are not offline.
            notifyHooksReconnected();

            // Track reconnections (Phase 2.1: WebSocket Inspector)
            if (this.stats.connectedAt !== null) {
                this.stats.reconnections!++;
                // Set reconnect flag for dj-auto-recover
                if (window.djust) window.djust._isReconnect = true;
                // Public CustomEvent consumed by dj-track-static (v0.6.0)
                // and available to application code that wants to react
                // to reconnect without patching internal WS state.
                document.dispatchEvent(new CustomEvent('djust:ws-reconnected'));
            }
            this.stats.connectedAt = Date.now();
            // Lazy views that asked for a connection, on whichever attempt opened.
            window.djust.lazyHydration?.connected();
        };

        this.ws.onclose = (event) => {
            // A navigation disconnect clears this.ws before the close event.
            // Its callback must not touch a subsequent mount's global state.
            if (this.ws !== socket) return;
            if (globalThis.djustDebug) console.log('[LiveView] WebSocket disconnected');
            this.viewMounted = false;
            // 4409: the server speaks another protocol (#3658). Its `reload`
            // frame usually came first; reconnecting would only be refused again.
            // (Named for the auth codes; a 4409 dispatches no auth event.)
            const authRefused = event.code === 4401 || event.code === 4403 || event.code === 4409;
            // Disable before notifying hooks: a refused session must not retry
            // the socket, host-root path, or SSE transport (#3265).
            if (authRefused) this.enabled = false;
            // An ordinary connection failure can still use HTTP: no held
            // event was sent. Never replay on auth refusal or navigation.
            this._finishPageMount(!authRefused && !this._intentionalDisconnect);

            // Connection state CSS classes
            document.body.classList.add('dj-disconnected');
            document.body.classList.remove('dj-connected');

            // Notify hooks of disconnection
            notifyHooksDisconnected();

            // An abnormal close cannot use this socket, but the normal
            // same-origin HTTP fallback still accepts events with CSRF checks.
            //
            // #2721: this POST is out-of-band and races the client's own
            // reconnect+remount. Traced, and it is bounded: the teardown
            // response is never applied to the DOM (11-event-handler.ts
            // `if (teardown) return`), and the POST path restores from and
            // saves back to the SESSION (mixins/request.py `post`). So if the
            // remount's restore wins the race, the POST's session write is
            // orphaned and the next WS save overwrites it — the edit is lost,
            // exactly as it was before this PR. If the POST wins, the edit
            // survives. Neither ordering corrupts client state, so the
            // recovery is worth the extra request.
            if (this._intentionalDisconnect || authRefused) cancelPendingRateLimits();
            else flushPendingRateLimits();

            // Phase 3: Optimistic updates
            optimisticUpdates.clear();
            pendingEvents.clear();

            // Event sequencing (#560): clear pending event state. Their
            // outcome (#4322): lost with the connection, unless we closed it.
            cancelEventRequests(this, null, {status: this._intentionalDisconnect ? 'cancelled' : 'disconnected'});
            takeServerUpdates(this);
            window.djust.uploads?.connectionLost?.(this, this._intentionalDisconnect);

            // Remove loading indicators from DOM
            clearOptimisticPending();

            // Skip reconnection logic if this was an intentional disconnect (TurboNav)
            if (this._intentionalDisconnect) {
                this._intentionalDisconnect = false;
                return;
            }

            if (authRefused) {
                // No automatic HTTP replay of pending edits after auth refusal.
                // Discard detached views that belong to the refused session.
                if (window.djust && window.djust.stickyPreserve && window.djust.stickyPreserve.clearStash) {
                    window.djust.stickyPreserve.clearStash();
                }
                document.body.removeAttribute('data-dj-reconnect-attempt');
                document.body.style.removeProperty('--dj-reconnect-attempt');
                this._removeReconnectBanner();
                // `code` is the numeric close code; `error_code` is the string
                // code of the refusal frame that preceded it, if one did (#3319).
                const refusalCode = this._lastRefusalCode || null;
                this._lastRefusalCode = null;
                if (event.code !== 4409) window.dispatchEvent(new CustomEvent('djust:auth-refused', {
                    detail: { code: event.code, reason: event.reason || '', error_code: refusalCode }
                }));
                // A bare 4409 (no `reload` frame on this socket): the server's
                // reload breaker tripped (#3658). The client's own 30 s guard
                // decides between one reload and `djust:error` protocol_mismatch.
                else if (this._protocolReloadSocket !== socket) protocolMismatch(this);
                this._protocolReloadSocket = null;
                return;
            }

            // #3186 upgrade path: a deployment under a path prefix that still
            // routes only the host-root /ws/live/ fails the first handshake on
            // the prefixed path. Try the host root once, provisionally: it is
            // adopted only if that socket opens (see onopen). If it fails too,
            // the normal backoff below goes back to the prefixed path, so a
            // transient failure (a restart, a rollout) cannot strand the page
            // on another app's socket.
            if (derivedUrl && !rootFallback && !this._wsRootAdopted && url !== rootUrl
                && this.stats.connectedAt === null && !this._wsPathFallbackTried) {
                this._wsPathFallbackTried = true;
                console.warn(
                    '[LiveView] The WebSocket handshake at %s failed before opening; trying the '
                    + 'host-root /ws/live/ once. Route <prefix>/ws/live/ to djust, or set '
                    + 'DJUST_WS_PATH = "/ws/live/" to keep the old path (#3186).',
                    url
                );
                this._wsRootFallbackPending = true;
                this.connect();
                return;
            }

            // Sticky LiveViews (Phase B): abnormal close invalidates
            // any detached sticky subtrees. The server will re-mount
            // sticky views from scratch on reconnect (new session,
            // new instances), so stash entries from the dead
            // connection cannot reattach — they'd only surface as
            // ``no-slot`` unmount events on the next navigation, or
            // worse, shadow a freshly re-mounted sticky. Clear the
            // stash before the reconnect attempt runs.
            if (window.djust && window.djust.stickyPreserve && window.djust.stickyPreserve.clearStash) {
                window.djust.stickyPreserve.clearStash();
            }

            if (this.reconnectAttempts < this.maxReconnectAttempts) {
                this.reconnectAttempts++;
                const baseDelay = this.reconnectDelay * Math.pow(2, this.reconnectAttempts - 1);
                const cappedBase = Math.min(baseDelay, this.maxReconnectDelayMs);
                const jitteredDelay = Math.max(this.minReconnectDelay, Math.random() * cappedBase);
                if (globalThis.djustDebug) console.log('[LiveView] Reconnecting in ' + Math.round(jitteredDelay) + 'ms (attempt ' + this.reconnectAttempts + '/' + this.maxReconnectAttempts + ')...');

                // Update reconnection UI state
                document.body.setAttribute('data-dj-reconnect-attempt', String(this.reconnectAttempts));
                document.body.style.setProperty('--dj-reconnect-attempt', String(this.reconnectAttempts));
                this._showReconnectBanner(this.reconnectAttempts, this.maxReconnectAttempts);

                // #3186: a derived URL is re-derived, so a failed provisional
                // root attempt does not become the URL every retry reuses.
                this._reconnectTimer = setTimeout(() => this.connect(derivedUrl ? null : url), jitteredDelay);
            } else {
                console.warn('[LiveView] Max reconnection attempts reached.');
                this.enabled = false;
                // If an SSE fallback is configured, hand off to it instead of
                // showing the connection error overlay.
                if (typeof this.onTransportFailed === 'function') {
                    if (globalThis.djustDebug) console.log('[LiveView] Invoking onTransportFailed for SSE fallback');
                    this.onTransportFailed();
                } else {
                    this._showConnectionErrorOverlay();
                }
            }
        };

        this.ws.onerror = (error) => {
            // Suppress error when disconnect() was called intentionally
            // (e.g. TurboNav navigation while WS is still connecting)
            if (this._intentionalDisconnect) return;
            // A page entering the back/forward cache MUST have its sockets
            // closed — the browser requires it for the page to be eligible,
            // and it reports the close as a connection failure. Going back
            // is not an error, and logging one made an ordinary back
            // navigation read as a broken page in the console.
            if (window.djust && window.djust._inBackForwardCache) return;
            console.error('[LiveView] WebSocket error:', error);
        };

        this.ws.onmessage = (event) => {
            if (this.ws !== socket) return;
            try {
                // Track received message (Phase 2.1: WebSocket Inspector)
                const messageBytes = event.data.length;
                this.stats.received++;
                this.stats.receivedBytes += messageBytes;

                const data = JSON.parse(event.data);

                // Add to message history
                this.trackMessage({
                    direction: 'received',
                    type: data.type,
                    size: messageBytes,
                    timestamp: Date.now(),
                    data: data
                });

                // Latency simulation on receive (DEBUG_MODE only)
                const simLatency = window.DEBUG_MODE && window.djust && window.djust._simulatedLatency;
                if (simLatency > 0) {
                    const jitter = (window.djust._simulatedJitter || 0);
                    const actual = Math.max(0, simLatency + (Math.random() * 2 - 1) * simLatency * jitter);
                    // Jitter never reorders frames: a frame is released no
                    // earlier than the one before it, as a socket delivers
                    // them (a digest frame follows its full manifest, #4307).
                    // One FIFO drained by one timer: two timers aimed at the
                    // same millisecond may fire in either order.
                    const now = Date.now();
                    this._simReleaseAt = Math.max(now + actual, this._simReleaseAt || 0);
                    (this._simQueue = this._simQueue || []).push([this._simReleaseAt, data, socket]);
                    if (!this._simTimer) this._simDrain();
                } else {
                    this.handleMessage(data, socket);
                }
            } catch (error) {
                console.error('[LiveView] Failed to parse message:', error);
            }
        };
    }

    // Release simulated-latency frames in arrival order (#4307). ``handleMessage``
    // is the queue-wrapper (#1098); its promise never rejects, so it is ignored.
    _simDrain() {
        this._simTimer = null;
        const queue = this._simQueue || [];
        while (queue.length && queue[0][0] <= Date.now()) {
            const [, data, socket] = queue.shift();
            this.handleMessage(data, socket);
        }
        if (queue.length) {
            this._simTimer = setTimeout(() => this._simDrain(), Math.max(0, queue[0][0] - Date.now()));
        }
    }

    /**
     * Public entry point — serializes rapid-fire messages.
     *
     * Each invocation chains onto the prior in-flight promise so that
     * adjacent inbound frames cannot interleave their internal awaits.
     * Without this, two frames arriving in quick succession could each
     * start `_handleMessageImpl`, then both `await handleServerResponse`,
     * and race on shared state like ``_pendingEventRefs`` /
     * ``_tickBuffer``. Closes #1098.
     *
     * The returned promise resolves AFTER this frame's drain completes;
     * callers may ignore it. Errors propagate through `.catch()` to
     * preserve unhandled-rejection visibility.
     */
    handleMessage(data: ServerFrame, socket = this.ws) {
        // A debug-latency callback may arrive after this connection is replaced.
        if (this.ws !== socket) return Promise.resolve();
        // Strip inbound copies of client-owned frame flags (#2829). One shared
        // helper, called at each transport's inbound entry — SSE and the HTTP
        // fallback call it too, so this is not the only choke point and must
        // not be described as one.
        stripClientOwnedFrameFlags(data);
        _recordParameterContractFrame(this, data);
        // #3319: a refusal frame is followed at once by its 4401/4403 close.
        // Remember its code here, at receipt and ahead of the message queue, so
        // `djust:auth-refused` reports it; any other frame makes it stale.
        if (data.type !== 'error') this._lastRefusalCode = null;
        else if (data.code === 'permission_denied') this._lastRefusalCode = data.code;
        const prev = this._inflight || Promise.resolve();
        const next = prev
            .then(() => {
                // Recheck after the queue wait as navigation/reconnect can replace
                // the socket meanwhile. A CLOSED but still-current auth socket
                // must retain its queued login redirect (#3265).
                if (this.ws !== socket) return;
                return this._handleMessageImpl(data);
            })
            .catch((err: any) => {
                console.error('[LiveView] handleMessage threw:', err);
            });
        this._inflight = next;
        return next;
    }

    async _handleMessageImpl(data: ServerFrame, inSlot = false) {
        // `inSlot`: the frame was already received; this is its application in
        // the context of the slot it is addressed to (`_handleSlotFrame`).
        if (!inSlot) {
            if (globalThis.djustDebug) console.log('[LiveView] Received: %s %o', String(data.type), data);
            // Shell-change fallback, mount metadata, signed snapshot and the
            // views mounted beside the page view (02c-frame-dispatch.ts).
            if (await routeInboundFrame(this, data)) return;
        }

        switch (data.type) {
            case 'connect':
                this.sessionId = data.session_id;
                // The server refuses a frame over this size; 0 = no limit.
                this.maxMessageSize = typeof data.max_message_size === 'number'
                    ? data.max_message_size : 0;
                // What the server accepts of binary upload frames (15-uploads.ts).
                this.uploadLimits = { rate: data.upload_rate, burst: data.upload_burst };
                if (globalThis.djustDebug) console.log('[LiveView] Session ID:', this.sessionId);
                this.autoMount();
                // The views hydrated beside the page view lived on the socket
                // that closed: mount them on this one (#3252).
                this.remountSlots();
                break;

            case 'mount': {
                _installParameterContracts(this, data.parameter_contracts, data.view!, true,
                    this._parameterContractFrames.get(data));
                if (data.view === this.primaryViewPath) {
                    globalThis.djust._mirrorPageParameterContracts?.(data.parameter_contracts, data.view);
                }
                const formRecoverySnapshot = window.djust._isReconnect
                    && data.view === this.primaryViewPath
                    && typeof window.djust._captureFormRecovery === 'function'
                    ? window.djust._captureFormRecovery() : null;
                this.viewMounted = true;
                // Direct mounts may arrive without a preceding autoMount.
                // Only a requested primary mount has a path to match (#2721).
                if (!inSlot && (!this.primaryViewPath || data.view === this.primaryViewPath)) {
                    this._finishPageMount(true);
                }
                if (globalThis.djustDebug) console.log('[LiveView] View mounted: %s', String(data.view));
                // #2966: the server's answer to a reconnect's track_static.
                if (data.stale_static && data.view === this.primaryViewPath &&
                    globalThis.djust.djTrackStatic) {
                    globalThis.djust.djTrackStatic.applyStaleStatic(data.stale_static);
                }

                // Remove dj-cloak from all elements (FOUC prevention)
                document.querySelectorAll('[dj-cloak]').forEach(el => el.removeAttribute('dj-cloak'));

                // Finish page loading bar on mount
                if (window.djust.pageLoading) window.djust.pageLoading.finish();
                if (data.view === this.primaryViewPath) window.djust.navigation?.scrollToPendingHash();

                // Initialize VDOM version from mount response (critical for patch generation)
                if (data.version !== undefined) {
                    setClientVdomVersion(data.version!);
                    if (globalThis.djustDebug) console.log('[LiveView] VDOM version initialized:', clientVdomVersion);
                }

                // #2721: only the PAGE view's mount is a view-replacement
                // boundary. Lazy/per-element/batch mounts land here too, on
                // the same socket, and must not reset the page view's
                // handler / cache / optimistic configuration. `view` is
                // always echoed on real mount frames (runtime.py:2526); when
                // it is absent AND no primary mount was ever requested, the
                // two are `undefined` and this is the page mount.
                if (data.view === this.primaryViewPath) installMountEventConfig(data);
                else installAdditionalMountEventConfig(data);

                // A live_redirect to another view class mounts that class here;
                // the page container's dj-view must follow it, as the SSE branch
                // does (03b-sse.ts), or a reconnect (autoMount reads dj-view)
                // mounts the old view at the new URL.
                if (typeof data.view === 'string' && data.view === this.primaryViewPath) {
                    const pageContainer = findPageViewContainer();
                    if (pageContainer && pageContainer.getAttribute('dj-view') !== data.view) {
                        pageContainer.setAttribute('dj-view', data.view);
                    }
                    // ...and so must its own dj-poll: the content swap below
                    // leaves the root's attributes as they were.
                    applyRootPoll((pageContainer || document.querySelector('[dj-root]:not(html):not(head)')) as HTMLElement,
                        data.root_poll);
                }

                // Initialize upload configurations from mount response
                if (data.upload_configs && window.djust.uploads) {
                    window.djust.uploads.setConfigs(data.upload_configs);
                }

                // OPTIMIZATION: Skip HTML replacement if content was pre-rendered via HTTP GET
                // Server sends has_ids flag to avoid client-side string search
                const hasDataDjAttrs = data.has_ids === true;
                if (this.skipMountHtml) {
                    // Content already rendered by HTTP GET - don't replace innerHTML
                    // #1610: morph the prerender DOM against the WS-mount HTML so
                    // any WS-context-divergent state (presence count,
                    // _websocket_session_id-keyed values, per-connection state)
                    // reaches the user. morphChildren preserves keyed nodes by
                    // id, so the dj-id stamp pass is folded into the morph.
                    // morphChildren is the same helper used by
                    // handleEmbeddedUpdate (~line 1127) and the html_recovery
                    // path (~line 641).
                    if (data.unchanged === true) {
                        // The mount rendered what the page GET did. The DOM is
                        // that render, with its dj-ids (_mountRenderToken).
                        window.djust._drafts?.restore(getLiveViewRoot());
                    } else if (hasDataDjAttrs && data.html) {
                        const _morphContainer = findPageViewContainer()
                                            || document.querySelector('[dj-root]:not(html):not(head)');
                        if (_morphContainer) {
                            _morphPrerenderedMount(_morphContainer as HTMLElement, data.html, formRecoverySnapshot, undefined, data.owned_children);
                            if (globalThis.djustDebug) console.log('[LiveView] Morphed pre-rendered DOM against WS-mount HTML (#1610)');
                        } else {
                            // Fallback: no [dj-view]/[dj-root] container found
                            // (unusual). Stamp dj-ids so subsequent ID-based
                            // patches still resolve.
                            _stampDjIds(data.html); // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
                            if (globalThis.djustDebug) console.log('[LiveView] No dj-view container — fell back to dj-id stamp');
                        }
                    } else {
                        if (globalThis.djustDebug) console.log('[LiveView] Skipping mount HTML - no dj-id attrs to apply');
                    }
                    this.skipMountHtml = false;
                    // Sticky LiveViews (Phase C Fix F1): the skipMountHtml
                    // branch is used when turbo-nav has pre-rendered the
                    // HTML (HTTP GET first). It was previously missing the
                    // post-mount sticky reattach — unreachable from
                    // ``live_redirect_mount`` today, but a foot-gun the
                    // moment a future path sets skipMountHtml=true on a
                    // redirect. Same no-op guard as the normal branch
                    // when stickyStash is empty.
                    if (window.djust.stickyPreserve && window.djust.stickyPreserve.reattachStickyAfterMount) {
                        window.djust.stickyPreserve.reattachStickyAfterMount();
                    }
                    // FIX #619: Defer reinitAfterDOMUpdate() to the next animation
                    // frame on pre-rendered mounts. Calling it synchronously here
                    // forces the browser to recalc layout mid-paint, which causes
                    // a visible flash on pages where the pre-rendered content has
                    // large elements (e.g. big dashboard stats) — the elements
                    // briefly render at the wrong size before settling. Deferring
                    // to the next frame lets the browser finish its current paint
                    // first. Form recovery + _mountReady must run AFTER reinit so
                    // handlers are bound when recovery fires, so the whole block
                    // moves into the rAF callback. Falls back to a synchronous call
                    // when requestAnimationFrame isn't available (JSDOM tests).
                    const runPostMount = () => {
                        reinitAfterDOMUpdate();
                        // Set mount ready flag so dj-mounted handlers only fire
                        // for elements added by subsequent VDOM patches, not on initial load
                        window.djust._mountReady = true;
                        // Trigger form recovery and dj-auto-recover after reconnect mount
                        if (window.djust._isReconnect) {
                            if (typeof window.djust._processFormRecovery === 'function') {
                                window.djust._processFormRecovery();
                            }
                            if (typeof window.djust._processAutoRecover === 'function') {
                                window.djust._processAutoRecover();
                            }
                        }
                    };
                    // #2194: rAF callbacks do NOT fire while the tab is
                    // hidden, and a page can easily be hidden at mount time —
                    // opened in a background tab, restored with the session, or
                    // prerendered. Scheduling the ONLY path to
                    // reinitAfterDOMUpdate()/_mountReady/form-recovery through
                    // rAF therefore leaves such a page permanently
                    // un-initialised: measured on a hidden tab, a queued rAF was
                    // still pending seconds later, _mountReady stayed undefined,
                    // and the #1610 mount morph had already wiped the
                    // [dj-virtual] shell with nothing to restore it.
                    //
                    // When the document is hidden there is no paint in progress,
                    // so FIX #619's reason for deferring (avoiding a mid-paint
                    // layout recalc that flashes) does not apply — run it now.
                    // The visible path is left exactly as it was, so #619 is
                    // unaffected.
                    if (document.hidden) {
                        runPostMount();
                    } else if (typeof requestAnimationFrame === 'function') {
                        // Belt-and-braces: a tab can also be occluded or
                        // minimised without `hidden` being true, and some
                        // browsers throttle rAF in those states too. Whichever
                        // of the two fires first wins; `done` makes it exactly
                        // once. The timeout is deliberately longer than a frame
                        // (~16ms) so rAF wins in the normal visible case and
                        // #619's paint ordering is preserved.
                        let done = false;
                        const once = () => { if (!done) { done = true; runPostMount(); } };
                        requestAnimationFrame(once);
                        setTimeout(once, 250);
                    } else {
                        runPostMount();
                    }
                } else if (data.html) {
                    // Fix #3 — cache the mount HTML for fast back-nav
                    // paint. Non-invasive: only runs when the SW bridge
                    // is present and we actually have HTML from the
                    // server (skipped when the client used pre-rendered
                    // HTTP content).
                    // ADR-038 D-b: a page the server marks ineligible
                    // (explicit exposure) is never written to the cache.
                    // E3-8: keyed by pathname + query.
                    try {
                        if (data.sw_cache !== 'no-store' && window.djust && window.djust._sw && typeof window.djust._sw.cacheVdom === 'function') {
                            // Pathname + query, the key popstate looks up (#2949).
                            const cacheUrl = (typeof window !== 'undefined' && window.location)
                                ? window.location.pathname + window.location.search
                                : '/';
                            window.djust._sw.cacheVdom(cacheUrl, data.html, typeof data.version === 'number' ? data.version : 0);
                        }
                    } catch (_e) {
                        // #1030 — best-effort cache write; only log under
                        // djustDebug so production console stays quiet but
                        // developers can diagnose cache misses.
                        if (globalThis.djustDebug) console.log('[LiveView] cache-write failed:', _e);
                    }
                    // No pre-rendered content - use server HTML directly
                    if (hasDataDjAttrs) {
                        if (globalThis.djustDebug) console.log('[LiveView] Hydrating DOM with dj-id attributes for reliable patching');
                    }
                    // Sticky LiveViews (Phase B): select a container that
                    // is NOT a sticky subtree root. When the old view is
                    // still in the DOM just before its innerHTML is
                    // replaced, a naive ``[dj-view]`` pick could return
                    // the sticky itself. ``[dj-sticky-root]`` is set by
                    // the server template tag on sticky wrappers —
                    // exclude them (and embedded children) from container
                    // selection via the shared helper (#2632).
                    let container = findPageViewContainer();
                    if (!container) {
                        container = document.querySelector('[dj-root]:not(html):not(head)');
                    }
                    if (container) {
                        // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
                        replaceContainerHtml(container as HTMLElement, data.html);
                        if (formRecoverySnapshot) window.djust._restoreFormRecovery(formRecoverySnapshot);
                        // #1848: innerHTML never executes inserted <script>.
                        // Re-run classic page scripts inside the dj-root so
                        // inline page JS behaves the same as on the morph path.
                        _runInsertedScripts(container as HTMLElement);
                        // #2058: same defense-in-depth warning as the
                        // pre-rendered/morph branch above.
                        _warnDeadScripts(container);
                        // Post-mount sticky reattach (Phase B). No-op
                        // when stickyStash is empty.
                        if (window.djust.stickyPreserve && window.djust.stickyPreserve.reattachStickyAfterMount) {
                            window.djust.stickyPreserve.reattachStickyAfterMount();
                        }
                        reinitAfterDOMUpdate();
                    }
                    this.skipMountHtml = false;
                    // Set mount ready flag so dj-mounted handlers only fire
                    // for elements added by subsequent VDOM patches, not on initial load
                    window.djust._mountReady = true;
                    // Trigger form recovery and dj-auto-recover after reconnect mount
                    if (window.djust._isReconnect) {
                        if (typeof window.djust._processFormRecovery === 'function') {
                            window.djust._processFormRecovery();
                        }
                        if (typeof window.djust._processAutoRecover === 'function') {
                            window.djust._processAutoRecover();
                        }
                    }
                }
                // The lazy views inside the page view that waited for this.
                if (!inSlot && data.view === this.primaryViewPath) window.djust.lazyHydration?.pageMounted();
                break;
            }

            case 'mount_batch': {
                // Mount-batch response (v0.6.0) — carries N per-view payloads.
                // Apply each to [data-djust-target="<target_id>"] within a
                // [dj-view] element, track per-target VDOM versions, and run
                // reinitAfterDOMUpdate() ONCE after the batch is applied.
                this.viewMounted = true;
                const views = Array.isArray(data.views) ? data.views : [];
                const failed = Array.isArray(data.failed) ? data.failed : [];
                if (!window.djust._clientVdomVersions) {
                    window.djust._clientVdomVersions = {};
                }
                for (const entry of views) {
                    const targetId = entry && entry.target_id;
                    if (!targetId) continue;
                    const container = document.querySelector(
                        '[dj-view][data-djust-target="' + CSS.escape(String(targetId)) + '"]'
                    );
                    if (!container) {
                        if (globalThis.djustDebug) {
                            console.warn('[LiveView] mount_batch: target not found: %s', String(targetId));
                        }
                        continue;
                    }
                    if (typeof entry.html === 'string') {
                        // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
                        teardownPollsIn(container, true);
                        container.innerHTML = entry.html;
                        // #2058: unlike the single-view mount branches above,
                        // mount_batch does NOT call _runInsertedScripts() —
                        // a classic <script> in a lazily-hydrated batched
                        // view is silently dead exactly like #1848. Loud
                        // DEBUG-mode warning until/unless that gap is closed.
                        _warnDeadScripts(container);
                    }
                    if (typeof entry.version === 'number') {
                        // eslint-disable-next-line security/detect-object-injection
                        window.djust._clientVdomVersions[targetId] = entry.version;
                    }
                    // Each batched view is a view of its own on the socket
                    // (#3252): it keeps its own VDOM cursor, and its events
                    // and frames are addressed to it by this target.
                    applySlotMount(this, entry, { html: 'none' });
                }
                for (const f of failed) {
                    if (globalThis.djustDebug) {
                        console.warn('[LiveView] mount_batch failed: %s %o', String(f.view || ''), f);
                    }
                }
                // Views the user may not see: each one's container shows its own
                // refusal, and nothing navigates (#3252).
                for (const refused of (Array.isArray(data.refused) ? data.refused : [])) {
                    applyViewRefusal(refused);
                }
                // Fix #4 — forward any navigate entries emitted by
                // on_mount redirect hooks to the navigation dispatcher.
                const navigates = Array.isArray(data.navigate) ? data.navigate : [];
                for (const nav of navigates) {
                    if (!nav || typeof nav.to !== 'string') continue;
                    if (window.djust.navigation && typeof window.djust.navigation.handleNavigation === 'function') {
                        window.djust.navigation.handleNavigation({
                            type: 'navigation',
                            action: 'live_redirect',
                            path: nav.to,
                        });
                    } else if (typeof window !== 'undefined' && window.location) {
                        // Fallback — hard navigation if the dispatcher
                        // isn't wired (non-LiveView pages).
                        // Scheme/origin guard via the SHARED helper so the WS
                        // and SSE `navigate` paths route through one
                        // implementation and can't drift (#1646, finding #16).
                        // server-controlled `nav.to` is generally trusted but
                        // defense-in-depth prevents an attacker who breaches the
                        // wire protocol from pivoting to open-redirect /
                        // javascript: scheme XSS. Allows same-origin absolute
                        // paths and absolute http(s) URLs (#1599); rejects
                        // protocol-relative (`//evil.com`) and `javascript:` /
                        // `data:` schemes.
                        // Closes CodeQL js/client-side-unvalidated-url-redirection.
                        const navTarget = window.djust.safeNavigationTarget(nav.to);
                        if (navTarget) {
                            window.location.href = navTarget; // codeql[js/xss] -- validated via safeNavigationTarget
                        } else if (globalThis.djustDebug) {
                            console.warn(
                                '[djust] live_redirect rejected unsafe target:',
                                nav.to,
                            );
                        }
                    }
                }
                if (views.length > 0) {
                    reinitAfterDOMUpdate();
                    window.djust._mountReady = true;
                }
                break;
            }

            case 'render':
                // One frame per turn result (#3658). A server-initiated one is
                // held, effects included, while this page's events are pending.
                if (this._holdServerFrame(data)) break;
                await applyRenderFrame(this, data);
                break;

            case 'html_recovery': {
                // Server response to request_html — morph DOM with recovered HTML.
                // Bypasses normal version tracking to avoid mismatch loops.
                const liveviewRoot = getLiveViewRoot();
                if (!liveviewRoot) {
                    window.location.reload();
                    break;
                }
                // Parsed in the root's namespace, inert (_parseRootFrameHtml).
                const newRoot = _parseRootFrameHtml(data.html!, liveviewRoot);
                morphChildren(liveviewRoot, newRoot as Element);
                // #2058: html_recovery morphs the same way the #1610 mount
                // path does, but never calls _runInsertedScripts() — a
                // classic <script> re-created by this morph is silently
                // dead exactly like #1848. Loud DEBUG-mode warning.
                _warnDeadScripts(liveviewRoot);
                setClientVdomVersion(data.version!);
                _refreshRenderParameterContracts(this, data);
                reinitAfterDOMUpdate();
                if (globalThis.djustDebug) {
                    // codeql[js/log-injection] -- data.version is a server-controlled integer
                    djLog('[LiveView] DOM recovered via morph, version: %s', String(data.version));
                }
                break;
            }

            case 'error':
                // A failed page mount (e.g. "View not found") leaves no view to
                // run a held action: release it to the HTTP fallback, as before
                // the hold existed (#4425).
                if (!inSlot && this.pendingPageMount) {
                    this._finishPageMount(true);
                    window.djust.lazyHydration?.pageMounted();
                }
                // codeql[js/log-injection] -- data.error and data.traceback are server-provided error messages, not user input
                console.error('[LiveView] Server error:', data.error);
                if (data.traceback) {
                    // codeql[js/log-injection] -- data.traceback is a server-provided stack trace, not user input
                    console.error('Traceback:', data.traceback);
                }

                // Non-recoverable errors (e.g. server restart lost state) — auto-reload
                if (data.recoverable === false) {
                    console.warn('[LiveView] Non-recoverable error, reloading page...');
                    window.location.reload();
                    break;
                }

                // Dispatch event for dev tools (debug panel, toasts)
                window.dispatchEvent(new CustomEvent('djust:error', {
                    detail: {
                        error: data.error,
                        // Stable machine-readable code (#3319), e.g. 'permission_denied'.
                        code: typeof data.code === 'string' ? data.code : null,
                        transient: data.transient === true,
                        view: typeof data.view === 'string' ? data.view : (this.primaryViewPath || null),
                        target_id: typeof data.target_id === 'string' ? data.target_id : null,
                        traceback: data.traceback || null,
                        event: data.event || this.lastEventName || null,
                        validation_details: data.validation_details || null
                    }
                }));

                // Clear pending event refs (#560)
                if (data.source !== 'async' &&
                    (data.ref == null || _pendingEventOwners.get(data.ref) === this)) {
                    cancelEventRequests(this, data.ref ?? null, eventErrorOutcome(data));
                    // A failed event does not invalidate earlier server pushes.
                    // Retain them until the other owned requests settle, then
                    // apply with the same version checks as a successful reply.
                    if (!hasPendingEventRequests(this)) {
                        await flushServerUpdates(this);
                    }
                }

                // Phase 5: Stop loading state on error
                if (data.source !== 'async' && data.ref == null && this.lastEventName) {
                    globalLoadingManager.stopLoading(this.lastEventName, this.lastTriggerElement as FormField | null);
                    this.lastEventName = null;
                    this.lastTriggerElement = null;
                }
                break;

            case 'pong':
                // Heartbeat response
                break;

            case 'upload_progress':
                // File upload progress update
                if (window.djust.uploads) {
                    window.djust.uploads.handleProgress(data);
                }
                break;

            case 'upload_registered':
                // Upload registration acknowledged
                // codeql[js/log-injection] -- data.ref and data.upload_name are server-assigned upload identifiers
                if (globalThis.djustDebug) console.log('[Upload] Registered: %s for %s', String(data.ref), String(data.upload_name));
                break;

            case 'upload_resumed':
                // Resumable upload — server replied to upload_resume
                // with the last accepted offset. Dispatched to the
                // pending resume promise inside 15-uploads.ts. (#821)
                if (window.djust.uploads && window.djust.uploads.handleResumed) {
                    window.djust.uploads.handleResumed(data);
                }
                break;

            case 'presence_event':
                // broadcast_to_presence() (and LiveCursorMixin's cursor_move)
                // fanned out to every session in the presence group (#3501).
                // A page-level frame (no target_id), dispatched on window like
                // djust:push_event, so system check T004 holds for it too.
                window.dispatchEvent(new CustomEvent('djust:presence', {
                    detail: { event: data.event, payload: data.payload }
                }));
                break;

            case 'child_update':
                // Sticky LiveViews Phase A: VDOM patch frame targeted at
                // a specific child view via view_id. Routed to 45-child-view.ts.
                if (window.djust.childView && window.djust.childView.handleChildUpdate) {
                    await window.djust.childView.handleChildUpdate(data);
                }
                if (this.lastEventName) {
                    globalLoadingManager.stopLoading(this.lastEventName, this.lastTriggerElement as FormField | null);
                    this.lastEventName = null;
                    this.lastTriggerElement = null;
                }
                break;

            case 'sticky_hold':
                // Sticky LiveViews Phase B: authoritative list of
                // preserved sticky view_ids. Emitted BEFORE the
                // companion ``mount`` frame so the client can drop
                // stash entries the server is NOT preserving
                // (permission revoked, no matching slot, etc.) before
                // the new HTML is applied.
                if (window.djust.stickyPreserve && window.djust.stickyPreserve.reconcileStickyHold) {
                    window.djust.stickyPreserve.reconcileStickyHold(data.views || []);
                }
                break;

            case 'sticky_update':
                // Sticky LiveViews Phase B: VDOM patch frame scoped to
                // a sticky subtree. Applies via the new
                // ``applyPatches(patches, rootEl)`` variant — the
                // sticky's dj-id namespace is independent of the
                // parent's, so doc-wide lookups would be incorrect.
                if (window.djust.stickyPreserve && window.djust.stickyPreserve.handleStickyUpdate) {
                    await window.djust.stickyPreserve.handleStickyUpdate(data);
                }
                if (this.lastEventName) {
                    globalLoadingManager.stopLoading(this.lastEventName, this.lastTriggerElement as FormField | null);
                    this.lastEventName = null;
                    this.lastTriggerElement = null;
                }
                break;

            case 'rate_limit_exceeded':
                // Server is dropping events due to rate limiting — show brief warning, do NOT retry
                // codeql[js/log-injection] -- data.message is a server-controlled rate limit message
                console.warn('[LiveView] Rate limited:', data.message || 'Too many events');
                if (data.ref != null) {
                    // The dropped event's own request (#4309): settle it, end
                    // its loading state, and apply what it held back.
                    await settleRateLimitedEvent(this, data);
                } else {
                    // No answer will come for the dropped event.
                    _releaseControls();
                    if (this.lastEventName) {
                        // Stop loading state if applicable
                        globalLoadingManager.stopLoading(this.lastEventName, this.lastTriggerElement as FormField | null);
                        this.lastEventName = null;
                        this.lastTriggerElement = null;
                    }
                }
                this._showRateLimitWarning();
                break;

            case 'hvr-applied':
                // Hot View Replacement (v0.6.1) — server swapped __class__
                // on the live view instance without losing state. Surface
                // the event so tests/app code can observe it, then show
                // the dev indicator toast.
                try {
                    document.dispatchEvent(new CustomEvent('djust:hvr-applied', {
                        detail: data,
                        bubbles: true,
                    }));
                } catch (e) {
                    if (globalThis.djustDebug) {
                        console.warn('[djust] hvr-applied dispatch failed', e);
                    }
                }
                if (globalThis.djust && globalThis.djust.hvr) {
                    globalThis.djust.hvr.showIndicator(data);
                }
                break;
            default:
                // The frames both transports apply alike (02c-frame-dispatch.ts).
                await dispatchCommonFrame(this, data);
        }
    }

    /** A frame addressed to a view mounted beside the page view (#3252); see handleSlotFrame. */
    async _handleSlotFrame(data: ServerFrame) {
        return handleSlotFrame(this, data, true);
    }

    /**
     * Event sequencing (#560): hold a server-initiated `render` frame (a tick,
     * broadcast, async result, push or NOTIFY turn) while this page's own
     * events are pending, and apply it, effects included, once they settle.
     * The server's pushes then neither consume an event's loading state nor
     * overtake its answer. Returns true when the frame was held.
     *
     * Arrival order is kept for the rest too: a frame that answers no event
     * (no `ref`: a `defer()` follow-up, an effects-only frame) is held behind
     * frames this socket already holds, so a deferred `live_redirect` or
     * `push_event` never lands before its own turn's held DOM part.
     */
    _holdServerFrame(data: ServerFrame) {
        const serverTurn = _SERVER_TURN_SOURCES.includes(data.source!) && hasPendingEventRequests(this);
        const behindHeld = !serverTurn && data.ref == null && _tickBuffer.length > 0 &&
            hasHeldServerUpdates(this);
        if (!serverTurn && !behindHeld) return false;
        // Marked so the version check treats the resulting gap as our own
        // deferral rather than a dropped patch (#2829). The marker is
        // client-side only and never goes back over the wire.
        const contiguous = (
            clientVdomVersion !== null &&
            typeof data.version === 'number' &&
            data.version === clientVdomVersion + 1
        );
        bufferServerUpdate(this, {
            ...data,
            _deferred: true,
            _versionConsumed: contiguous,
        }, data);
        // Consume the version HERE, at receipt — but ONLY when it is
        // CONTIGUOUS with the cursor. The frame has arrived and will be
        // applied on flush, so a contiguous version must already be accounted
        // for; otherwise the next in-order frame (an event response arriving
        // after this deferral) sees a phantom gap in a sequence the server
        // issued legitimately, and forces a full-HTML recovery (#2829).
        //
        // Contiguity is the whole guard. Consuming a NON-contiguous version
        // would vouch for every version between the cursor and this frame —
        // frames the server allocated and never shipped, the drop class
        // `_hotreload_broadcast_suppressed` exists for (#763/#2215/#2233).
        //
        // Declining the version is only half of it: the decision has to
        // SURVIVE to the flush, or the replay re-vouches for the frame. So the
        // frame carries `_versionConsumed`, and the replay advances the cursor
        // only for frames whose version really was consumed. A declined frame
        // falls through to the strict check and the loss still surfaces — via
        // the closing frame, or via the flush when the window closed with an
        // acknowledgement that carries no DOM part.
        if (contiguous) {
            setClientVdomVersion(data.version!);
        }
        if (globalThis.djustDebug) {
            djLog('[LiveView] Buffered %s frame (v%s) — waiting for %d pending event(s)', String(data.source), String(data.version), _pendingEventRefs.size);
        }
        return true;
    }

    /**
     * Send a mount frame.
     *
     * @param {string} viewPath  Dotted view path.
     * @param {Object} params    Initial mount kwargs.
     * @param {Object} options   ``{primary: true}`` marks the PAGE-level view
     *   (`autoMount`). #2721: everything else mounting on this socket — lazy
     *   hydration, `hydrateAll`, the `mount_batch` fallback — is an ADDITIONAL
     *   view whose mount reply must not reset the page view's client config.
     *   ``{targetId}`` names the container such a view fills (#3252), and
     *   ``{hasPrerendered}`` says whether it already holds server-rendered HTML.
     */
    /**
     * Send a ``live_redirect_mount`` — the client-initiated view REPLACEMENT
     * that ``live_redirect`` and a back/forward ``popstate`` perform over the
     * same socket (18-navigation.ts, both senders route through here).
     *
     * #2705: this is the navigation boundary #2721 could not see. That fix
     * keys the full config reset in ``case 'mount'`` on
     * ``data.view === primaryViewPath``, recorded by ``autoMount``. A
     * ``live_redirect`` never re-runs ``autoMount``: its mount reply echoes
     * the NEW view's path, which cannot equal the recorded one, so the reply
     * took the ADDITIVE (sibling) branch — view A's ``@debounce`` /
     * ``@throttle`` config and optimistic rules kept governing
     * view B, and a timer armed on A before the navigation fired against B.
     *
     * Two things happen here, once per navigation, never per event:
     *   1. every pending handler-level and element-level timer is CANCELLED
     *      (not flushed — the same choice ``disconnect()`` makes for an
     *      intentional teardown, and what #2705 asks for: the edit belongs
     *      to a view the user is leaving, and a flush would race the
     *      redirect the server just issued);
     *   2. the NEW view becomes the primary, so its mount reply takes the
     *      full-reset branch. The reset itself stays in ``case 'mount'`` so
     *      config is replaced exactly once, when the new view's config
     *      arrives — events dispatched in the send->reply window still
     *      belong to the old view and keep its gate.
     * Sibling mounts (lazy hydration, ``mount_batch``) are untouched: they
     * never come through here, so they stay additive (#2721).
     */
    liveRedirectMount(outgoing: Params) {
        this._finishPageMount(false);
        cancelPendingRateLimits();
        // The server tears down every view on the socket (the views hydrated
        // beside the page view too, #3252); the destination page's own lazy
        // containers are not hydrated yet.
        clearSlots();
        this.primaryViewPath = outgoing.view;
        this.sendMessage(outgoing);
    }

    mount(viewPath: string, params = {}, options: Params = {}) {
        if (!this.enabled || !this.ws || this.ws.readyState !== WebSocket.OPEN) {
            return false;
        }

        if (options.primary) {
            this.primaryViewPath = viewPath;
            this._beginPageMount();
        }

        if (globalThis.djustDebug) console.log('[LiveView] Mounting view:', viewPath);
        // Detect browser timezone for server-side local time rendering
        let clientTimezone = null;
        try {
            clientTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
        } catch (e) {
            console.warn('[LiveView] Could not detect browser timezone:', e);
        }

        const frame: Params = {
            type: 'mount',
            view: viewPath,
            params: params,
            tab: djustTabId(),
            url: window.location.pathname,
            has_prerendered: options.hasPrerendered ?? (this.skipMountHtml || false),  // Tell server we have pre-rendered content
            client_timezone: clientTimezone  // IANA timezone string (e.g. "America/New_York")
        };
        // A view mounted beside the page view (lazy hydration, #3252) names the
        // container it fills: the server adds it to the socket instead of
        // replacing the page view, and addresses its frames with this id.
        if (options.targetId) frame.target_id = options.targetId;
        // ADR-044: the server runs this mount as a `reconnect` turn. A hint
        // only (turn middleware sees `turn.kind`); nothing security-relevant
        // depends on it.
        if (window.djust && window.djust._isReconnect) frame.reconnect = true;
        else if (options.primary && this.skipMountHtml) {
            const shown = _mountRenderToken();
            if (shown) {
                frame.render_digest = shown.token;
                frame.render_elements = shown.elements;
            }
            // #4525: the islands this page was sent after itself.
            const fills = document.querySelector('meta[name="djust-islands"]');
            if (fills) frame.islands = fills.getAttribute('content');
        }
        // #2966: a reconnecting page view asks whether its tracked assets
        // are stale (dj-track-static). Shared with the SSE mount (#1646).
        const trackStatic = globalThis.djust.djTrackStatic;
        if (options.primary && trackStatic) {
            Object.assign(frame, trackStatic.mountFields(Boolean(window.djust._isReconnect)));
        }
        // #3988: the page view's client-held state comes back on a reconnect.
        // Never for a view mounted beside it: the server ships no token for one.
        const snapshot = options.primary ? reconnectStateSnapshot(viewPath) : null;
        if (snapshot) frame.state_snapshot = snapshot;
        const serial = options.primary ? reconnectStateSerial(viewPath) : null;
        if (serial !== null) frame.state_serial = serial;
        this.sendMessage(frame);
        return true;
    }

    /**
     * Track a WebSocket message in the history (Phase 2.1: WebSocket Inspector)
     * @param {Object} message - Message metadata
     */
    trackMessage(message: Params) {
        this.stats.messages!.unshift(message);
        // Keep only last 50 messages
        if (this.stats.messages!.length > 50) {
            this.stats.messages = this.stats.messages!.slice(0, 50);
        }
    }

    /**
     * Send a message via WebSocket with tracking (Phase 2.1: WebSocket Inspector)
     * @param {Object} data - Data to send (will be JSON stringified)
     */
    sendMessage(data: Params) {
        // #3658: every mount verb names the protocol this bundle speaks.
        if (_PROTOCOL_VERBS.has(data.type)) data = { ...data, protocol: window.djust.PROTOCOL };
        const message = JSON.stringify(data);
        const messageBytes = message.length;

        // A frame over the server's max_message_size would be refused; report
        // it here, through the same path as the server's refusal.
        const limit = this.maxMessageSize || 0;
        if (limit && messageBytes * 3 > limit) {
            const size = new TextEncoder().encode(message).length;
            if (size > limit) {
                this.handleMessage({
                    type: 'error',
                    code: 'message_too_large',
                    // Same text as the server's refusal, whose "Message too
                    // large (N bytes)" prefix clients parse (signature-pad.js).
                    error: `Message too large (${size} bytes); the server's max_message_size is ${limit}. ` +
                        'Not sent. Send files with UploadMixin, or raise ' +
                        "DJUST_CONFIG['max_message_size'].",
                    event: data.event || null,
                    ref: data.ref ?? null,
                });
                return;
            }
        }

        // Track sent message
        this.stats.sent++;
        this.stats.sentBytes += messageBytes;

        // Add to message history
        this.trackMessage({
            direction: 'sent',
            type: data.type,
            size: messageBytes,
            timestamp: Date.now(),
            data: data
        });

        // Latency simulation (DEBUG_MODE only)
        const simLatency = window.DEBUG_MODE && window.djust && window.djust._simulatedLatency;
        if (simLatency > 0) {
            const jitter = (window.djust._simulatedJitter || 0);
            const actual = Math.max(0, simLatency + (Math.random() * 2 - 1) * simLatency * jitter);
            setTimeout(() => this.ws!.send(message), actual);
        } else {
            // Send the message
            this.ws!.send(message);
        }
    }

    /**
     * Mount again every view hydrated beside the page view, on a new socket
     * (reconnect): the server holds no view for a connection that closed.
     */
    remountSlots() {
        const urlParams = djustQueryParams(window.location.search);
        for (const [targetId, slot] of Array.from(_mountedSlots.entries())) {
            // Asked for when this socket opened, before the server's greeting.
            if (slot.socket && slot.socket === this.ws) continue;
            const container = slotContainer(targetId);
            if (!container) {
                forgetSlot(targetId);
                continue;
            }
            _slotVersions.set(targetId, null);
            this.mount(slot.viewPath, urlParams, { targetId: targetId, hasPrerendered: true });
        }
    }

    /**
     * Tell the server a view hydrated beside the page view is gone (its
     * container was removed). The page view and the other views stay live.
     */
    unmountView(targetId: string) {
        if (!_mountedSlots.has(targetId)) return false;
        forgetSlot(targetId);
        if (!this.enabled || !this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
        this.sendMessage({ type: 'unmount', target_id: targetId });
        return true;
    }

    autoMount() {
        // The page-level container (#2632). The former
        // `[dj-root][dj-view]` fallback was dead code — `[dj-view]` is a
        // strict superset of it, so it could never match when the primary
        // lookup returned null — and is removed rather than kept unreachable.
        const container = findPageViewContainer();

        if (container) {
            const viewPath = container.getAttribute('dj-view');
            if (viewPath) {
                // OPTIMIZATION: Check if content was already rendered by HTTP GET
                // We still send mount message (server needs to initialize session),
                // but we'll skip applying the HTML response
                const hasContent = container.innerHTML && container.innerHTML.trim().length > 0;

                if (hasContent) {
                    if (globalThis.djustDebug) console.log('[LiveView] Content pre-rendered via HTTP - will skip HTML in mount response');
                    this.skipMountHtml = true;
                }

                // Always send mount message to initialize server-side session
                // Pass URL query params so server mount can read filters (e.g., ?sender=80)
                const urlParams = djustQueryParams(window.location.search);
                this.mount(viewPath, urlParams, { primary: true });
            } else {
                console.warn('[LiveView] Container found but no view path specified');
            }
        } else {
            console.warn('[LiveView] No LiveView container found for auto-mounting');
        }
    }

    sendEvent(eventName: string, params = {}, triggerElement = null, slotId = null) {
        if (!this.enabled || !this.ws || this.ws.readyState !== WebSocket.OPEN) {
            return false;
        }

        if (!this.viewMounted) {
            console.warn('[LiveView] View not mounted. Event ignored:', eventName);
            return false;
        }

        const request = registerEventRequest(this, eventName, triggerElement);
        try {
            this.sendMessage({
                type: 'event',
                event: eventName,
                params: params,
                ref: request.ref,
                // An event from inside a view mounted beside the page view
                // runs on that view (#3252).
                ...slotFrameFields(slotId || slotIdFor(triggerElement)!)
            });
        } catch (error) {
            cancelEventRequests(this, request.ref, {status: 'disconnected'});
            throw error;
        }
        return request.promise;
    }

    // Removed duplicate applyPatches and patch helper methods
    // Now using centralized handleServerResponse() -> applyPatches()

    /**
     * Handle scoped HTML update for an embedded child LiveView.
     * Replaces only the innerHTML of the embedded view's container div.
     */
    handleEmbeddedUpdate(data: ServerFrame) {
        return applyEmbeddedUpdate(data);
    }

    _showReconnectBanner(attempt: number, maxAttempts: number) {
        let banner = document.getElementById('dj-reconnecting-banner');
        if (!banner) {
            banner = document.createElement('div');
            banner.id = 'dj-reconnecting-banner';
            banner.className = 'dj-reconnecting-banner';
            banner.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:99998;background:#f59e0b;color:#1c1917;text-align:center;padding:6px 16px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;font-size:13px;font-weight:600;';
            document.body.appendChild(banner);
        }
        banner.textContent = 'Reconnecting\u2026 (attempt ' + attempt + ' of ' + maxAttempts + ')';
    }

    _removeReconnectBanner() {
        const banner = document.getElementById('dj-reconnecting-banner');
        if (banner) banner.remove();
    }

    _showConnectionErrorOverlay() {
        // Only show in DEBUG mode
        if (!window.DEBUG_MODE) return;

        // Don't duplicate
        if (document.getElementById('djust-connection-error-overlay')) return;

        const overlay = document.createElement('div');
        overlay.id = 'djust-connection-error-overlay';
        overlay.style.cssText = `
            position: fixed; bottom: 0; left: 0; right: 0; z-index: 99999;
            background: linear-gradient(135deg, #1e1b4b 0%, #312e81 100%);
            border-top: 3px solid #ef4444; padding: 20px 24px;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            color: #e2e8f0; font-size: 14px; box-shadow: 0 -4px 20px rgba(0,0,0,0.4);
        `;
        overlay.innerHTML = `
            <div style="display:flex; align-items:flex-start; gap:16px; max-width:900px; margin:0 auto;">
                <span style="font-size:24px; line-height:1;">❌</span>
                <div style="flex:1;">
                    <div style="font-weight:700; font-size:16px; margin-bottom:8px; color:#fca5a5;">
                        WebSocket Connection Failed
                    </div>
                    <div style="margin-bottom:10px; color:#cbd5e1; line-height:1.6;">
                        djust could not establish a WebSocket connection. Common causes:
                    </div>
                    <ul style="margin:0 0 12px 18px; padding:0; color:#94a3b8; line-height:1.8;">
                        <li>ASGI server not running (need <code style="background:#1e293b;padding:2px 6px;border-radius:3px;color:#a5f3fc;">daphne</code> or <code style="background:#1e293b;padding:2px 6px;border-radius:3px;color:#a5f3fc;">uvicorn</code>, not <code style="background:#1e293b;padding:2px 6px;border-radius:3px;color:#a5f3fc;">manage.py runserver</code>)</li>
                        <li>If using daphne, wrap HTTP handler with <code style="background:#1e293b;padding:2px 6px;border-radius:3px;color:#a5f3fc;">ASGIStaticFilesHandler</code> or use <code style="background:#1e293b;padding:2px 6px;border-radius:3px;color:#a5f3fc;">djust.asgi.get_application()</code></li>
                        <li>WebSocket route not configured (need <code style="background:#1e293b;padding:2px 6px;border-radius:3px;color:#a5f3fc;">/ws/live/</code> path)</li>
                    </ul>
                    <div style="display:flex; gap:12px; align-items:center; flex-wrap:wrap;">
                        <code style="background:#1e293b; padding:6px 12px; border-radius:4px; color:#86efac; font-size:13px;">
                            python manage.py djust_check
                        </code>
                        <span style="color:#64748b; font-size:12px;">← Run this to diagnose configuration issues</span>
                    </div>
                </div>
                <button onclick="this.parentElement.parentElement.remove()" style="background:none;border:none;color:#64748b;cursor:pointer;font-size:20px;padding:4px;">✕</button>
            </div>
        `;
        document.body.appendChild(overlay);
    }

    _showRateLimitWarning() {
        // Show a brief non-intrusive toast; debounce so rapid limits don't spam
        if (this._rateLimitToast) return;
        const toast = document.createElement('div');
        toast.textContent = 'Slow down — some actions were dropped';
        toast.style.cssText = `
            position: fixed; bottom: 20px; right: 20px; z-index: 99999;
            background: #f59e0b; color: #1c1917; padding: 10px 18px;
            border-radius: 8px; font-size: 13px; font-weight: 600;
            box-shadow: 0 4px 12px rgba(0,0,0,0.2); opacity: 0;
            transition: opacity 0.3s; pointer-events: none;
        `;
        document.body.appendChild(toast);
        this._rateLimitToast = toast;
        requestAnimationFrame(() => { toast.style.opacity = '1'; });
        setTimeout(() => {
            toast.style.opacity = '0';
            setTimeout(() => { toast.remove(); this._rateLimitToast = null; }, 300);
        }, 2500);
    }

    startHeartbeat(interval = 30000) {
        // Guard: prevent multiple heartbeat intervals
        if (this.heartbeatInterval) {
            if (globalThis.djustDebug) console.log('[LiveView] Heartbeat already running, skipping duplicate');
            return;
        }

        this.heartbeatInterval = setInterval(() => {
            if (this.ws && this.ws.readyState === WebSocket.OPEN) {
                this.sendMessage({ type: 'ping' });
            }
        }, interval);
        if (globalThis.djustDebug) console.log('[LiveView] Heartbeat started (interval:', interval, 'ms)');
    }
}

Object.assign(LiveViewWebSocket.prototype, _pageMountHold);

// Expose LiveViewWebSocket to window for client-dev.js to wrap
window.djust.LiveViewWebSocket = LiveViewWebSocket;
// #1848: exposed so the mount handler (and tests) can re-execute classic
// inline <script> inside the morphed/innerHTML'd dj-root.
window.djust._runInsertedScripts = _runInsertedScripts;
// #2058: exposed so every insertion path (and tests) can warn about a
// classic <script> a morph/patch left dead.
window.djust._warnDeadScripts = _warnDeadScripts;

// Global WebSocket instance.
// `let` (NOT const) — 14-init.ts reassigns this when switching transports
// (HTTP/WS/SSE) and on TurboNav reconnect. Auto-fix to const broke the
// transport-switch path; tests relied on this rebinding (#1351). ESLint
// can't see the cross-file reassignment from per-file analysis.
// eslint-disable-next-line prefer-const
export let liveViewWS: Transport | null = null;
/** Other modules cannot assign an import, so they call this. */
export function setLiveViewWS(value: typeof liveViewWS) { liveViewWS = value; }

/**
 * The back/forward cache, which closes our socket for us.
 *
 * A page is only eligible for the cache with no open WebSocket, so the browser
 * closes ours on the way out and reports it as a connection failure. Going
 * back is not an error.
 *
 * The ordering is the whole difficulty. The browser does not deliver that
 * close while the page is frozen; it dispatches `error` and `close` on the
 * restored page, immediately AFTER `pageshow`. So the flag that tells
 * `onerror` to stay quiet cannot be cleared in the `pageshow` handler — doing
 * that lets the close through as an error on every back navigation. It is
 * cleared once the replacement socket is up, with a timer as a backstop so a
 * failed reconnect cannot leave real errors suppressed for good.
 */
const BFCACHE_QUIET_MS = 1500;

window.addEventListener('pagehide', (event) => {
    window.djust = window.djust || {};
    if (event.persisted) {
        window.djust._inBackForwardCache = true;
    }
});

window.addEventListener('pageshow', (event) => {
    window.djust = window.djust || {};
    if (!event.persisted) {
        window.djust._inBackForwardCache = false;
        return;
    }
    const stopSuppressing = () => {
        if (window.djust) window.djust._inBackForwardCache = false;
    };
    document.addEventListener('djust:ws-reconnected', stopSuppressing, { once: true });
    setTimeout(stopSuppressing, BFCACHE_QUIET_MS);

    if (!liveViewWS || typeof liveViewWS.connect !== 'function') return;
    // An SSE stream needs its view and the page's URL, and its `connect()` does
    // not refuse a duplicate: close the one the cache froze, then open another.
    // At once, before the browser reports the frozen one as failed.
    if (liveViewWS.transportName === 'sse') {
        if (!liveViewWS.enabled || !liveViewWS.primaryViewPath) return;
        liveViewWS.disconnect({status: 'disconnected'});
        liveViewWS.connect(liveViewWS.primaryViewPath, djustQueryParams(window.location.search));
        return;
    }
    // `readyState` cannot be trusted here: a socket the browser has already
    // closed to make the page eligible still reads OPEN until the close is
    // dispatched a moment later. Treating that as a healthy connection was
    // what let the error through. Just ask to connect — `connect()` refuses
    // a duplicate, so this is a no-op if the socket really is up, and the
    // backoff timer the close schedules is a no-op once this one is.
    liveViewWS.reconnectAttempts = 0;
    setTimeout(() => (liveViewWS as LiveViewWebSocket).connect(), 0);
});
