import { djustQueryParams, djustTabId } from './00b-core-constants.ts';
import { stripClientOwnedFrameFlags } from './02-response-handler.ts';
import {
    _PROTOCOL_VERBS,
    applyRenderFrame,
    dispatchCommonFrame,
    handleSlotFrame,
    protocolMismatch,
    routeInboundFrame,
} from './02c-frame-dispatch.ts';
import {
    _morphPrerenderedMount,
    _pageMountHold,
    _warnDeadScripts,
    findPageViewContainer,
    reconnectStateSerial,
    reconnectStateSnapshot,
} from './03-websocket.ts';
import {
    _mountedSlots,
    _slotVersions,
    cancelEventRequests,
    eventErrorOutcome,
    registerEventRequest,
    setClientVdomVersion,
} from './04-cache.ts';
import { cancelPendingRateLimits, installMountEventConfig } from './05-handler-rate-limit.ts';
import { _installParameterContracts, _recordParameterContractFrame } from './08-event-parsing.ts';
import { reinitAfterDOMUpdate } from './09-event-binding.ts';
import { globalLoadingManager } from './10-loading-states.ts';
import { applyRootPoll, replaceContainerHtml } from './12-vdom-patch.ts';
import { clearSlots, forgetSlot, slotContainer, slotFrameFields, slotIdFor } from './13b-view-slots.ts';
import { notifyHooksDisconnected, notifyHooksReconnected } from './19-hooks.ts';


// ============================================================================
// SSE (Server-Sent Events) Transport for djust LiveView
//
// Fallback transport used when WebSocket is unavailable (e.g. corporate proxies).
// Architecture:
//   Server → Client : EventSource (text/event-stream at /djust/sse/<session_id>/)
//   Client → Server : HTTP POST  to /djust/sse/<session_id>/event/
//
// Feature limitations vs WebSocket transport (documented in docs/sse-transport.md):
//   - No binary file uploads
//   - No presence tracking
//   - No MessagePack binary encoding
//
// Views mounted beside the page view (dj-lazy containers, #3252) are independent
// views of the session, as on the WebSocket: each mounts with a `mount` frame
// that names its container (`target_id`), the server addresses every frame of it
// the same way, and the shared slot code in 13b-view-slots.ts applies them.
// ============================================================================

/** Members added from outside the class, next to its own. */
export interface LiveViewSSE extends PageMountHold {
    ws?: undefined;
    _protocolReloadSocket?: any;
    reconnectAttempts?: number;
    _holdServerFrame?: undefined;
    httpOnly?: boolean;
    _parameterManifest?: any;
    _parameterManifests?: any;
}

export class LiveViewSSE {
    declare sessionId: string | null;
    declare eventSource: EventSource | null;
    declare sseBaseUrl: string | null;
    declare enabled: boolean;
    declare transportName: string;
    declare viewMounted: boolean;
    declare primaryViewPath: string | null;
    declare _hasConnectedBefore: boolean;
    declare lastEventName: string | null;
    declare lastTriggerElement: Element | null;
    declare stats: TransportStats;
    declare _streamAcked: boolean | undefined;
    declare _connectParams: Params;
    declare _pendingViewPath: string | null;
    declare _pendingMountParams: Params | null;
    declare _replacingView: boolean | undefined;
    declare _reconnectView: any;
    declare _freshIdRetried: boolean | undefined;
    declare _parameterContracts: Map<any, any>;
    declare _parameterContractApplied: Map<any, any>;
    declare _parameterContractHeld: Map<any, any>;
    declare _parameterContractFrames: WeakMap<any, any>;
    declare _parameterContractSequence: number;
    declare _inflight: any;

    constructor() {
        this.sessionId = null;
        this.eventSource = null;
        this.sseBaseUrl = null;
        this.enabled = true;
        // Lets the lazy-hydration manager (13-lazy-hydration.ts) tell this
        // transport from the WebSocket one without referencing either class.
        this.transportName = 'sse';
        this.viewMounted = false;
        this.primaryViewPath = null;
        this._hasConnectedBefore = false;
        this.lastEventName = null;
        this.lastTriggerElement = null;
        // Mirror LiveViewWebSocket interface for interoperability
        this.stats = { sent: 0, received: 0, sentBytes: 0, receivedBytes: 0 };
    }

    /**
     * Open an SSE stream and mount the view.
     *
     * @param {string} viewPath  Dotted Python path to the LiveView class
     * @param {Object} params    URL query params forwarded to mount()
     */
    connect(viewPath: string, params: Params = {}) {
        if (!this.enabled) return;
        this.primaryViewPath = viewPath;
        if (globalThis.djustDebug) console.log('[SSE] Connecting, view:', viewPath);

        // Session ID is generated client-side; the server stores it as the
        // lookup key so event POSTs can reach the right session.
        this.sessionId = this._generateSessionId();
        // #3164: set when this stream's sse_connect ack arrives; kept so a
        // fresh-id retry can remount with the same params.
        this._streamAcked = false;
        this._connectParams = params;
        // Resolved via window.djust.sseUrl() — honors FORCE_SCRIPT_NAME and
        // custom mount prefixes (closes #992). Default '/djust/' preserved
        // for deployments that don't use {% djust_client_config %}.
        this.sseBaseUrl = window.djust.sseUrl
            ? window.djust.sseUrl(`sse/${this.sessionId}/`)
            : `/djust/sse/${this.sessionId}/`;

        // GET-time mount via ?view= is preserved for back-compat: clients
        // pinned to the pre-#1237 server still mount that way. New clients
        // ALSO post a mount frame on open (idempotent server-side via the
        // runtime's early-return when view_instance is already set), which
        // is the only path that includes ``url`` for URL-kwarg resolution
        // (fixes #1237 bug 1).
        // Every value of a repeated key goes on the stream URL (#4125):
        // `new URLSearchParams(params)` would join a list into "a,b".
        const urlParams = new URLSearchParams();
        for (const [key, value] of Object.entries(params || {})) {
            for (const item of (Array.isArray(value) ? value : [value])) urlParams.append(key, item);
        }
        urlParams.set('view', viewPath);
        urlParams.set('_djust_url', window.location.pathname);
        urlParams.set('_djust_tab', djustTabId());
        // #4525: the islands this page was sent after itself.
        const fills = document.querySelector('meta[name="djust-islands"]');
        if (fills) urlParams.set('_djust_islands', fills.getAttribute('content')!);
        urlParams.set('protocol', String(window.djust.PROTOCOL));
        // #2966: dj-track-static. The stream GET is the mount, and an
        // EventSource auto-reconnect re-requests this same URL, so the page's
        // tracked asset URLs ride it (a POSTed mount frame would be a no-op).
        const trackStatic = globalThis.djust.djTrackStatic;
        if (trackStatic) {
            trackStatic.streamParams().forEach((url: string) => {
                urlParams.append('_djust_track_static', url);
            });
        }
        const streamUrl = `${this.sseBaseUrl}?${urlParams.toString()}`;
        const pageUrl = window.location.pathname + window.location.search;

        // withCredentials: true ensures the Django session cookie is sent
        // with the EventSource GET. Without it, authenticated views fail
        // their `check_view_auth` server-side and the user is redirected
        // to login on every mount — an infinite mount→navigate loop.
        // Closes #1277. Same-origin cookies SHOULD be sent by default
        // per the EventSource spec, but explicit `withCredentials: true`
        // is the conventional opt-in that avoids any browser-version
        // ambiguity (some older browsers treat default as "omit").
        this.eventSource = new EventSource(streamUrl, { withCredentials: true });
        // #4434: hold page actions from stream start until this stream's page
        // mount, as the WebSocket does (#4425): an action sent over HTTP now
        // races the mount, whose older HTML then replaces the page.
        this._beginPageMount();

        // Stash these so onopen can post the mount frame.
        this._pendingViewPath = viewPath;
        this._pendingMountParams = params;

        this.eventSource.onopen = () => {
            // Connection state CSS classes
            document.body.classList.add('dj-connected');
            document.body.classList.remove('dj-disconnected');

            // Hooks that got disconnected() (this stream dropped, or the
            // WebSocket did before this fallback opened) get reconnected().
            notifyHooksReconnected();

            // Track reconnections for form recovery
            if (this._hasConnectedBefore) {
                // #4322: the server replaced the session, so an answer to an
                // event sent before the drop is lost; settle it now.
                cancelEventRequests(this, null, {status: 'disconnected'});
                if (window.djust) window.djust._isReconnect = true;
                this._replacingView = true;
                // #4322: the page still shows this view; its mount is morphed
                // in, as over WebSocket, so widgets keep their instances.
                this._reconnectView = this.primaryViewPath;
            }
            this._hasConnectedBefore = true;

            // #1237: send a WS-shaped mount frame so the runtime can resolve
            // URL kwargs from window.location.pathname (the SSE endpoint
            // path is NOT the page URL). Idempotent server-side.
            if (this._pendingViewPath) {
                this._sendMountFrame(this._pendingViewPath, this._pendingMountParams || {});
                this._pendingViewPath = null;
                this._pendingMountParams = null;
            }
        };

        this.eventSource.onmessage = (event) => {
            try {
                this.stats.received++;
                this.stats.receivedBytes += event.data.length;
                const data = JSON.parse(event.data);
                if (data && data.type === 'sse_connect') {
                    this._streamAcked = true;
                    this._freshIdRetried = false;
                }
                // ``handleMessage`` is the queue-wrapper (#1098); its
                // returned promise is the chain-tail with an internal
                // ``.catch`` that already logs and swallows. The returned
                // promise never rejects, so we just ignore it.
                this.handleMessage(data);
            } catch (err) {
                console.error('[SSE] Failed to parse message:', err);
            }
        };

        this.eventSource.onerror = (_err) => {
            // EventSource retries its original URL. After SPA navigation that
            // URL names the previous page; open a fresh owner-bound stream for
            // the current route instead of remounting the wrong view.
            if (this.eventSource && pageUrl !== window.location.pathname + window.location.search) {
                // disconnect() drops held actions: they belong to the page
                // the user left (#4434).
                this.disconnect({status: 'disconnected'});
                this.connect(this.primaryViewPath!, djustQueryParams(window.location.search));
                return;
            }
            // #4434: a stream failure before the page mount sends held actions
            // over HTTP once. A fresh-id retry below starts a new hold, which
            // the held actions then wait for instead (11-event-handler.ts).
            this._finishPageMount(true);
            // #3164: the server refuses (409) a session id that is live under
            // another owner, e.g. after a login or logout in another tab
            // rotated the session. EventSource never retries a non-200, so
            // when a connection fails before its sse_connect ack, retry once
            // with a fresh id. The server acks every (re)connection, so a
            // drop (EventSource about to reconnect by itself) clears the ack
            // and the reconnect must earn its own.
            if (this.eventSource && this.eventSource.readyState !== EventSource.CLOSED) {
                this._streamAcked = false;
                // #4322: the reconnect gets a fresh server session; pending
                // answers on the dropped one never arrive.
                cancelEventRequests(this, null, {status: 'disconnected'});
            }
            if (this.eventSource && this.eventSource.readyState === EventSource.CLOSED
                && !this._streamAcked && !this._freshIdRetried) {
                const retryParams = this._connectParams || {};
                this.disconnect({status: 'disconnected'}); // resets the flag; set it for this retry
                this._freshIdRetried = true;
                this.connect(this.primaryViewPath!, retryParams);
                return;
            }
            // EventSource auto-reconnects; we only disable on persistent failure.
            // onerror fires on every connection hiccup, so guard against noise.
            if (this.eventSource && this.eventSource.readyState === EventSource.CLOSED) {
                console.warn('[SSE] EventSource closed unexpectedly.');
                this.enabled = false;
                cancelEventRequests(this, null, {status: 'disconnected'});
                // Connection state CSS classes
                document.body.classList.add('dj-disconnected');
                document.body.classList.remove('dj-connected');
            }
            // The stream dropped (EventSource retries by itself) or closed:
            // hooks get disconnected() once, as over WebSocket (#3656).
            notifyHooksDisconnected();
        };
    }

    /**
     * Cleanly close the SSE stream (e.g. during TurboNav page transitions).
     * @param {Object|null} [why] how pending events settle (#4322): omitted
     *   for an intentional close ('cancelled'); the stream-drop paths pass
     *   {status: 'disconnected'}.
     */
    disconnect(why: Params|null = null) {
        this._parameterContracts = new Map();
        this._parameterContractApplied = new Map();
        this._parameterContractHeld = new Map();
        this._parameterContractFrames = new WeakMap();
        this._parameterContractSequence = 0;
        cancelEventRequests(this, null, why);
        // Held page actions belong to this stream's page: drop them (#4434).
        // A stream failure that should send them releases them first.
        this._finishPageMount(false);
        // TurboNav may already have replaced the URL/DOM. Cancel immediately,
        // before a delayed close callback could send old-view edits to the new URL.
        cancelPendingRateLimits();
        if (this.eventSource) {
            this.eventSource.close();
            this.eventSource = null;
        }
        this.viewMounted = false;
        this.sessionId = null;
        // #3164: the one fresh-id retry belongs to one page's stream; a
        // navigation (TurboNav, a new mount) starts with it available again.
        this._freshIdRetried = false;

        // Remove connection state CSS classes on intentional disconnect
        document.body.classList.remove('dj-connected');
        document.body.classList.remove('dj-disconnected');

        if (globalThis.djustDebug) console.log('[SSE] Disconnected');
    }

    /**
     * Public entry point — serializes rapid-fire messages.
     *
     * Each invocation chains onto the prior in-flight promise so adjacent
     * inbound SSE frames cannot interleave their internal awaits. Same
     * shape as `LiveViewWebSocket.handleMessage`. Closes #1098.
     */
    handleMessage(data: ServerFrame) {
        // Strip inbound copies of client-owned frame flags (#2829). SSE never
        // buffers, so its version check would otherwise be suppressible by a
        // wire-supplied ``_deferred`` — the flag is client-owned and only the
        // WebSocket buffering path may set it.
        stripClientOwnedFrameFlags(data);
        _recordParameterContractFrame(this, data);
        const prev = this._inflight || Promise.resolve();
        const next = prev
            .then(() => this._handleMessageImpl(data))
            .catch((err: any) => {
                console.error('[SSE] handleMessage threw:', err);
            });
        this._inflight = next;
        return next;
    }

    /**
     * Handle a server-pushed message.
     * The message format is identical to the WebSocket protocol so that
     * 02-response-handler.ts and all other message-handling modules work
     * without modification.
     */
    async _handleMessageImpl(data: ServerFrame, inSlot = false) {
        // `inSlot`: the frame was already received; this is its application in
        // the context of the view it is addressed to (`_handleSlotFrame`).
        if (!inSlot) {
            if (globalThis.djustDebug) console.log('[SSE] Received:', data.type, data);
            // Shell-change fallback, mount metadata, signed snapshot and the
            // views mounted beside the page view (02c-frame-dispatch.ts).
            if (await routeInboundFrame(this, data)) return;
        }

        switch (data.type) {

            case 'sse_connect':
                // Session ID confirmation from server (informational only — we
                // already know our session ID since we generated it).
                if (globalThis.djustDebug) console.log('[SSE] Connection acknowledged, session:', data.session_id);
                break;

            case 'mount': {
                this.viewMounted = true;
                this._freshIdRetried = false; // #3164: a new mount re-arms the retry
                if (typeof data.view === 'string') this.primaryViewPath = data.view;
                _installParameterContracts(this, data.parameter_contracts, data.view!, true,
                    this._parameterContractFrames.get(data));
                if (data.view === this.primaryViewPath) {
                    globalThis.djust._mirrorPageParameterContracts?.(data.parameter_contracts, data.view);
                }
                if (globalThis.djustDebug) console.log('[SSE] View mounted:', data.view);
                // #2966: the server's answer to a reconnect's track_static.
                if (data.stale_static && data.view === this.primaryViewPath &&
                    globalThis.djust.djTrackStatic) {
                    globalThis.djust.djTrackStatic.applyStaleStatic(data.stale_static);
                }

                // Remove dj-cloak from all elements (FOUC prevention)
                document.querySelectorAll('[dj-cloak]').forEach(el => el.removeAttribute('dj-cloak'));

                // Finish page loading bar on mount
                if (window.djust.pageLoading) window.djust.pageLoading.finish();

                if (data.version !== undefined) {
                    setClientVdomVersion(data.version);
                }
                installMountEventConfig(data);
                // A reconnect's mount replaces the page's markup: keep what the
                // user had typed for form recovery and dj-auto-recover, as the
                // WebSocket mount does (03-websocket.ts, #4178).
                const formRecoverySnapshot = window.djust._isReconnect
                    && typeof window.djust._captureFormRecovery === 'function'
                    ? window.djust._captureFormRecovery() : null;

                if (data.html) {
                    // #2632: the PAGE container — a sticky/embedded root
                    // with a valueless dj-view must not receive the page.
                    let container = findPageViewContainer();
                    if (!container) container = document.querySelector('[dj-root]:not(html):not(head)');
                    if (container) {
                        if (typeof data.view === 'string') container.setAttribute('dj-view', data.view);
                        applyRootPoll(container as HTMLElement, data.root_poll);
                        const hasDataDjAttrs = data.has_ids === true;
                        if (hasDataDjAttrs && (!this._replacingView || data.view === this._reconnectView)) {
                            // The page was prerendered over HTTP: morph it
                            // against the mount HTML, as the WebSocket mount
                            // does (#1610), so mount-time state such as
                            // ADR-034 component identities reaches the DOM.
                            _morphPrerenderedMount(container as HTMLElement, data.html, formRecoverySnapshot, undefined, data.owned_children);
                        } else {
                            // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
                            replaceContainerHtml(container as HTMLElement, data.html);
                            if (formRecoverySnapshot) window.djust._restoreFormRecovery(formRecoverySnapshot);
                            // #2058: the SSE mount path never calls
                            // _runInsertedScripts() (WS-only fix) — a classic
                            // <script> is silently dead here exactly like
                            // #1848. Loud DEBUG-mode warning.
                            _warnDeadScripts(container);
                        }
                        reinitAfterDOMUpdate();
                        // Set mount ready flag so dj-mounted handlers only fire
                        // for elements added by subsequent VDOM patches, not on initial load
                        window.djust._mountReady = true;
                    }
                }
                this._replacingView = false;
                this._reconnectView = null;
                // The views hydrated beside the page view lived on the session
                // that closed (a reconnect, a fresh-id retry): mount them on this
                // one (#3252). None are registered on the first mount, and a
                // navigation cleared them.
                this.remountSlots();
                // The lazy views that were waiting for the page view to mount (#3252).
                window.djust.lazyHydration?.pageMounted();
                window.djust.navigation?.scrollToPendingHash();
                // Trigger form recovery and dj-auto-recover after reconnect mount
                if (window.djust._isReconnect) {
                    if (typeof window.djust._processFormRecovery === 'function') {
                        window.djust._processFormRecovery();
                    }
                    if (typeof window.djust._processAutoRecover === 'function') {
                        window.djust._processAutoRecover();
                    }
                }
                // #4434: the page now shows this mount; held actions go out
                // over the message POST, once.
                if (!inSlot) this._finishPageMount(true);
                break;
            }

            case 'render':
                // One frame per turn result (#3658): DOM part, then effects.
                await applyRenderFrame(this, data);
                break;

            case 'error':
                // A failed page mount leaves no view to run a held action:
                // release it to the HTTP fallback, as the WebSocket does (#4434).
                if (!inSlot) this._finishPageMount(true);
                console.error('[SSE] Server error:', data.error);
                // The view that frame names is not mounted on the server (its
                // session was replaced, or it was refused): drop the client's
                // registration so a reconnect does not mount it again (#3252).
                if (data.code === 'view_unavailable' && typeof data.target_id === 'string') {
                    forgetSlot(data.target_id);
                }
                window.dispatchEvent(new CustomEvent('djust:error', {
                    detail: {
                        error: data.error,
                        code: typeof data.code === 'string' ? data.code : null,
                        transient: data.transient === true,
                        view: typeof data.view === 'string' ? data.view : (this.primaryViewPath || null),
                        target_id: typeof data.target_id === 'string' ? data.target_id : null,
                        traceback: data.traceback || null
                    }
                }));
                if (data.source !== 'async') {
                    cancelEventRequests(this, data.ref ?? null, eventErrorOutcome(data));
                }
                if (data.source !== 'async' && data.ref == null && this.lastEventName) {
                    globalLoadingManager.stopLoading(this.lastEventName, this.lastTriggerElement as FormField | null);
                    this.lastEventName = null;
                    this.lastTriggerElement = null;
                }
                if (data.source !== 'async') this._recoverFailedNavigation();
                break;

            default:
                // The frames both transports apply alike (02c-frame-dispatch.ts).
                if (!(await dispatchCommonFrame(this, data)) && globalThis.djustDebug) {
                    console.log('[SSE] Unknown message type:', data.type);
                }
        }
    }

    /** Mount a replacement page over the existing owner-bound stream. */
    liveRedirectMount(outgoing: Params) {
        if (!this.enabled || !this.viewMounted) return false;
        cancelPendingRateLimits();
        // The server tears down every view of the session, the ones hydrated
        // beside the page view too (#3252); the destination's own lazy
        // containers are not hydrated yet.
        clearSlots();
        // has_ids describes the incoming markup, not whether the current DOM
        // already represents it. Navigation must replace the previous page.
        this._replacingView = true;
        this._reconnectView = null;
        this.primaryViewPath = outgoing.view;
        this.viewMounted = false;
        this._freshIdRetried = false; // #3164: a new page gets its own retry
        return this.sendMessage(outgoing);
    }

    _recoverFailedNavigation() {
        if (!this._replacingView || this.viewMounted) return;
        this._replacingView = false;
        this.disconnect();
        // History already points at the destination. Let Django resolve and
        // authorize it normally rather than strand the old DOM at a new URL.
        window.location.reload();
    }

    /**
     * Send an event to the server via HTTP POST.
     *
     * Returns true if the event was dispatched, false if not (mirrors
     * LiveViewWebSocket.sendEvent so 11-event-handler.ts works unchanged).
     *
     * Since #1237, this delegates to ``sendMessage`` so every existing
     * ``liveViewWS.sendEvent(...)`` call site flows through the same
     * one POST per frame path used by mount / url_change / etc.
     *
     * @param {string}      eventName      Handler name on the LiveView
     * @param {Object}      params         Event parameters
     * @param {Element|null} triggerElement DOM element that triggered the event
     * @param {string|null}  slotId        Container address of the view the event
     *                                     belongs to (#3252); null for the page view
     */
    sendEvent(eventName: string, params: Params = {}, triggerElement: Element|null = null, slotId: string|null = null) {
        if (!this.enabled || !this.viewMounted) {
            return false;
        }

        const request = registerEventRequest(this, eventName, triggerElement as HTMLElement | null);
        try {
            // An event from inside a view mounted beside the page view runs on
            // that view (#3252); the page view's carries no address.
            if (!this.sendMessage({
                type: 'event', event: eventName, params, ref: request.ref,
                ...slotFrameFields(slotId || slotIdFor(triggerElement as HTMLElement)!),
            })) {
                cancelEventRequests(this, request.ref, {status: 'disconnected'});
            }
        } catch (error) {
            cancelEventRequests(this, request.ref, {status: 'disconnected'});
            throw error;
        }
        return request.promise;
    }

    /** A frame addressed to a view mounted beside the page view (#3252); see handleSlotFrame. */
    async _handleSlotFrame(data: ServerFrame) {
        return handleSlotFrame(this, data, false);
    }

    /**
     * Mount a view beside the page view (lazy hydration, #3252): the frame names
     * the container the view fills, so the server adds it to the session instead
     * of replacing the page view.
     *
     * @param {string} viewPath  Dotted view path.
     * @param {Object} params    Initial mount kwargs.
     * @param {Object} options   ``{targetId}`` the container's address,
     *                           ``{hasPrerendered}`` whether it holds server HTML.
     */
    mount(viewPath: string, params: Params = {}, options: Params = {}) {
        if (!this.enabled || !this.viewMounted || !options.targetId) return false;
        let clientTimezone = null;
        try { clientTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch { /* noop */ }
        return this.sendMessage({
            type: 'mount',
            view: viewPath,
            params,
            tab: djustTabId(),
            url: window.location.pathname,
            has_prerendered: options.hasPrerendered ?? false,
            client_timezone: clientTimezone,
            target_id: options.targetId,
        });
    }

    /**
     * Mount again every view hydrated beside the page view on a new session
     * (the stream reconnected): the server holds no view for a stream that
     * closed.
     */
    remountSlots() {
        if (!this.enabled || !this.viewMounted) return;
        const urlParams = djustQueryParams(window.location.search);
        for (const [targetId, slot] of Array.from(_mountedSlots.entries())) {
            if (!slotContainer(targetId)) {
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
        if (!this.enabled || !this.viewMounted) return false;
        return this.sendMessage({ type: 'unmount', target_id: targetId });
    }

    sendTeardownEvent(eventName: string, params: Params, _triggerElement: HTMLElement | null) {
        // The outgoing page cannot await a stream reply. Preserve the existing
        // keepalive dispatch contract without retaining an orphaned request.
        if (!this.enabled || !this.viewMounted) return false;
        return this.sendMessage({ type: 'event', event: eventName, params }, true);
    }

    /**
     * Send a wire-shape message to the server via HTTP POST.
     *
     * #1237 parity with ``LiveViewWebSocket.sendMessage``. Every call site
     * in 18-navigation.ts / 02-response-handler.ts / 13-lazy-hydration.ts
     * / 15-uploads.ts that does ``liveViewWS.sendMessage({type, ...})``
     * works transparently when the SSE transport is active.
     *
     * Returns true on accepted dispatch, false if the transport is
     * disabled. Errors during the underlying ``fetch`` are caught and
     * reported via ``[SSE]`` console error + loading-manager teardown
     * (mirrors the legacy sendEvent error-handling).
     *
     * @param {Object} data  Wire message; must include ``type``.
     */
    sendMessage(data: Params, keepalive = false) {
        if (!this.enabled) return false;

        if (_PROTOCOL_VERBS.has(data.type)) data = { ...data, protocol: window.djust.PROTOCOL };
        const body = JSON.stringify(data);
        this.stats.sent++;
        this.stats.sentBytes += body.length;

        const triggerElement = this.lastTriggerElement;
        const eventName = (data && data.type === 'event') ? data.event : null;

        fetch(`${this.sseBaseUrl}message/`, {
            method: 'POST',
            keepalive,
            headers: { 'Content-Type': 'application/json', 'X-Djust-Protocol': String(window.djust.PROTOCOL) },
            // Explicit credentials: 'include' to mirror the EventSource
            // GET's withCredentials: true. Without this, the Django session
            // cookie isn't sent on the message POST and dispatch fails
            // auth. Closes #1277 (sibling — same root cause).
            credentials: 'include',
            body,
        })
            .then(async r => {
                // #3658: the server speaks another protocol.
                if (r.status === 409 && (await r.clone().json().catch(() => null))?.code === 'protocol_mismatch') {
                    protocolMismatch(this);
                    return null;
                }
                if (!r.ok) throw Object.assign(new Error(`HTTP ${r.status}`), {status: r.status});
                return r.json();
            })
            .catch(err => {
                console.error('[SSE] Message POST failed:', err);
                if (eventName && data.ref != null) {
                    // #4322: refused by the server (429: rate limited), or not delivered.
                    cancelEventRequests(this, data.ref, err.status
                        ? eventErrorOutcome({error: err.message, code: err.status === 429 ? 'rate_limited' : null})
                        : {status: 'disconnected'});
                } else if (eventName) {
                    globalLoadingManager.stopLoading(eventName, triggerElement as FormField | null);
                    this.lastEventName = null;
                    this.lastTriggerElement = null;
                }
                if (data.type === 'live_redirect_mount') this._recoverFailedNavigation();
            });

        return true;
    }

    /**
     * Send a mount frame to the server.
     *
     * #1237: introduces a WS-shaped mount frame containing
     * ``url: window.location.pathname`` so the runtime resolves URL
     * kwargs (pk, slug, ...) from the actual page URL — fixing the bug
     * where SSE-mounted views with path params received empty kwargs.
     */
    _sendMountFrame(viewPath: string, params = {}) {
        let tz = null;
        try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch { /* noop */ }
        // dj-track-static URLs ride the stream GET, not this frame (#2966).
        const frame: Params = {
            type: 'mount',
            view: viewPath,
            params,
            tab: djustTabId(),
            url: window.location.pathname,
            has_prerendered: false,
            client_timezone: tz,
        };
        // #3988: as the WebSocket mount does (reconnectStateSnapshot, 03-websocket.ts).
        const snapshot = reconnectStateSnapshot(viewPath);
        if (snapshot) frame.state_snapshot = snapshot;
        const serial = reconnectStateSerial(viewPath);
        if (serial !== null) frame.state_serial = serial;
        return this.sendMessage(frame);
    }

    /**
     * No-op: SSE keepalives are handled server-side via comment lines.
     * This method exists so callers that call liveViewWS.startHeartbeat() work
     * without branching.
     */
    startHeartbeat() {
        // SSE transport uses server-side keepalive comments — no client heartbeat needed.
    }

    // ------------------------------------------------------------------ //
    // Private helpers
    // ------------------------------------------------------------------ //

    _generateSessionId() {
        if (typeof crypto !== 'undefined' && crypto.randomUUID) {
            return crypto.randomUUID();
        }
        // Fallback using crypto.getRandomValues() — cryptographically secure,
        // available in all modern environments (IE 11+, Node 15+).
        if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
            const buf = new Uint8Array(16);
            crypto.getRandomValues(buf);
            buf[6] = (buf[6] & 0x0f) | 0x40; // UUID version 4
            buf[8] = (buf[8] & 0x3f) | 0x80; // UUID variant bits
            const hex = Array.from(buf, b => b.toString(16).padStart(2, '0')).join('');
            return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
        }
        throw new Error('djust: Web Crypto API is required but not available in this environment.');
    }
}

// The page-mount hold, shared with the WebSocket (03-websocket.ts, #4434).
Object.assign(LiveViewSSE.prototype, _pageMountHold);

// Expose to window for 14-init.ts transport negotiation
window.djust.LiveViewSSE = LiveViewSSE;
