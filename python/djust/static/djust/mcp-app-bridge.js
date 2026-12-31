/*
 * djust in an MCP App: a WebSocket stand-in for the sandbox an AI chat client
 * shows an app in. Loaded before the djust client, only by the page
 * djust.mcp.apps serves.
 *
 * The sandbox allows no network connection of its own. Frames travel over an
 * app-only MCP tools/call through the host, supporting:
 *   - push/streaming server updates without polling (MCP resource update
 *     notifications + event-driven wait channel with monotonic seq ordering);
 *   - chunked binary file uploads encoded as ordered `b64:` frames;
 *   - virtual history shim for dj-patch / dj-navigate inside opaque origins;
 *   - bidirectional LLM context (`ui/update-model-context`) and chat messages
 *     (`ui/message`);
 *   - accessible native <dialog> consent prompts & instant revocation bar
 *     for ADR-002 / ADR-005 agent actions.
 */
(function () {
    const config = JSON.parse(document.getElementById('djust-mcp-app').textContent);
    const host = window.parent;
    const CONNECTING = 0, OPEN = 1, CLOSED = 3;
    const BINARY_PREFIX = 'b64:';
    const DEFAULT_WAIT_MS = 25000;

    // ------------------------------------------------------------------
    // Scoped styles for native <dialog> consent prompt & revocation bar
    // (Modern Web Guidance: overscroll-behavior: contain on dialog:modal
    //  and dialog::backdrop; never set display unconditionally on dialog.)
    // ------------------------------------------------------------------
    (function injectConsentStyles() {
        if (!document.head) return;
        const style = document.createElement('style');
        style.textContent = [
            'dialog.djust-mcp-consent:modal { overscroll-behavior: contain; max-width: 28rem; width: calc(100% - 2rem); border: 1px solid var(--color-border-primary, #cbd5e1); border-radius: 10px; padding: 1.25rem; background: var(--color-background-primary, Canvas); color: var(--color-text-primary, CanvasText); font: 14px/1.45 system-ui, -apple-system, sans-serif; }',
            'dialog.djust-mcp-consent::backdrop { overflow: hidden; overscroll-behavior: contain; background: rgba(15, 23, 42, 0.55); }',
            'dialog.djust-mcp-consent[open] { display: block; }',
            '.djust-mcp-consent h1 { margin: 0 0 0.5rem; font-size: 1rem; font-weight: 600; }',
            '.djust-mcp-consent p { margin: 0 0 0.5rem; }',
            '.djust-mcp-consent pre { margin: 0.5rem 0 0.75rem; padding: 0.5rem; border-radius: 6px; background: var(--color-background-secondary, rgba(127,127,127,0.12)); overflow-x: auto; font-size: 12px; }',
            '.djust-mcp-consent-actions { display: flex; gap: 0.5rem; justify-content: flex-end; flex-wrap: wrap; margin-top: 0.75rem; }',
            '.djust-mcp-consent-actions button { padding: 0.45rem 0.85rem; border-radius: 6px; border: 1px solid var(--color-border-primary, #94a3b8); background: transparent; color: inherit; cursor: pointer; font: inherit; }',
            '.djust-mcp-consent-actions button[value="allow_once"], .djust-mcp-consent-actions button[value="allow_session"] { border-color: var(--color-accent, #2563eb); }',
            '.djust-mcp-consent-bar { position: sticky; top: 0; z-index: 9999; display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; padding: 0.4rem 0.75rem; background: var(--color-background-secondary, #eff6ff); color: var(--color-text-primary, #1e293b); border-bottom: 1px solid var(--color-border-primary, #bfdbfe); font: 12px/1.3 system-ui, -apple-system, sans-serif; }',
            '.djust-mcp-consent-bar button { padding: 0.25rem 0.6rem; border-radius: 4px; border: 1px solid currentColor; background: transparent; color: inherit; cursor: pointer; font: inherit; }',
        ].join('\n');
        document.head.appendChild(style);
    })();

    // ------------------------------------------------------------------
    // Virtual history shim for sandboxed opaque origins (`about:srcdoc`)
    // so dj-patch / dj-navigate do not throw SecurityError on pushState.
    // ------------------------------------------------------------------
    (function installVirtualHistoryShim() {
        let needsShim = false;
        try {
            needsShim = window.origin === 'null' || window.location.protocol === 'about:';
        } catch (_) {
            needsShim = true;
        }
        if (!needsShim || !window.history) return;

        const VIRTUAL_ORIGIN = 'https://djust-mcp-app.invalid';
        const initialPath =
            typeof config.url === 'string' && config.url.startsWith('/') ? config.url : '/';
        const NativeURL = window.URL;
        const origPush = window.history.pushState && window.history.pushState.bind(window.history);
        const origReplace = window.history.replaceState && window.history.replaceState.bind(window.history);
        const stack = [{ state: null, url: VIRTUAL_ORIGIN + initialPath }];
        let index = 0;

        function currentEntry() {
            return stack.at(index) || { state: null, url: VIRTUAL_ORIGIN + initialPath };
        }

        function resolveVirtual(url) {
            const base = currentEntry().url;
            if (url == null) return base;
            try {
                return new NativeURL(String(url), base).href;
            } catch (_) {
                return base;
            }
        }

        function record(mode, state, url) {
            const nextUrl = resolveVirtual(url);
            if (mode === 'push') {
                stack.splice(index + 1);
                stack.push({ state: state, url: nextUrl });
                index = stack.length - 1;
            } else {
                stack.splice(index, 1, { state: state, url: nextUrl });
            }
            window.__djustMcpVirtualUrl = nextUrl;
        }

        if (typeof NativeURL === 'function') {
            class McpVirtualURL extends NativeURL {
                constructor(input, base) {
                    const current = currentEntry().url;
                    const opaqueHref = window.location && window.location.href;
                    if (
                        arguments.length >= 2 &&
                        (base === opaqueHref || base === 'about:srcdoc' || base === 'null')
                    ) {
                        super(input, current);
                    } else if (
                        arguments.length === 1 &&
                        (input === opaqueHref || input === 'about:srcdoc')
                    ) {
                        super(current);
                    } else if (arguments.length >= 2) {
                        super(input, base);
                    } else {
                        super(input);
                    }
                }

                get origin() {
                    const real = super.origin;
                    if (real === VIRTUAL_ORIGIN) {
                        return window.location ? window.location.origin : 'null';
                    }
                    if (this.protocol !== 'http:' && this.protocol !== 'https:') {
                        return this.protocol + '//opaque';
                    }
                    return real;
                }
            }
            window.URL = McpVirtualURL;
        }

        window.history.pushState = function (state, unused, url) {
            try {
                if (origPush) return origPush(state, unused, url);
            } catch (_) {
                record('push', state, url);
            }
        };
        window.history.replaceState = function (state, unused, url) {
            try {
                if (origReplace) return origReplace(state, unused, url);
            } catch (_) {
                record('replace', state, url);
            }
        };
        window.history.back = function () {
            if (index > 0) {
                index -= 1;
                const entry = currentEntry();
                window.__djustMcpVirtualUrl = entry.url;
                window.dispatchEvent(new PopStateEvent('popstate', { state: entry.state }));
            }
        };
        window.history.forward = function () {
            if (index < stack.length - 1) {
                index += 1;
                const entry = currentEntry();
                window.__djustMcpVirtualUrl = entry.url;
                window.dispatchEvent(new PopStateEvent('popstate', { state: entry.state }));
            }
        };
    })();

    // ------------------------------------------------------------------
    // JSON-RPC with the host, over postMessage
    // ------------------------------------------------------------------
    let lastId = 0;
    const calls = new Map();

    function post(message) {
        // The host's origin is not known to the page (sandboxed opaque iframe).
        // Messages go strictly to window.parent, and inbound messages require
        // event.source === host.
        host.postMessage(Object.assign({ jsonrpc: '2.0' }, message), '*');
    }

    function request(method, params) {
        const id = ++lastId;
        return new Promise(function (resolve, reject) {
            calls.set(id, { resolve: resolve, reject: reject });
            post({ id: id, method: method, params: params });
        });
    }

    let resolveArguments;
    const toolArguments = new Promise(function (resolve) { resolveArguments = resolve; });

    function applyHostContext(context) {
        if (!context) return;
        const root = document.documentElement;
        if (context.theme === 'light' || context.theme === 'dark') {
            root.setAttribute('data-theme', context.theme);
            root.style.colorScheme = context.theme;
        }
        const variables = (context.styles && context.styles.variables) || {};
        for (const [name, value] of Object.entries(variables)) {
            if (name.startsWith('--') && typeof value === 'string') root.style.setProperty(name, value);
        }
    }

    function publishModelContext(ctx) {
        if (!ctx) return;
        const isObj = typeof ctx === 'object';
        const structured = isObj && ctx.structuredContent ? ctx.structuredContent : (isObj ? ctx : null);
        const text = isObj && typeof ctx.text === 'string'
            ? ctx.text
            : JSON.stringify(structured !== null ? structured : ctx);
        const params = { content: [{ type: 'text', text: text }] };
        if (structured && typeof structured === 'object') {
            params.structuredContent = structured;
        }
        request('ui/update-model-context', params).catch(function () {});
    }

    function sendChatMessage(payload) {
        if (!payload || !payload.text) return;
        const role = payload.role === 'assistant' ? 'assistant' : 'user';
        request('ui/message', {
            role: role,
            content: [{ type: 'text', text: String(payload.text) }],
        }).catch(function () {});
    }

    // ------------------------------------------------------------------
    // Accessible native <dialog> consent prompt & active-envelope bar
    // (ADR-005 + Modern Web Guidance)
    // ------------------------------------------------------------------
    let consentDialog = null;
    let consentBar = null;

    function updateConsentBar(socket, status) {
        if (!document.body) return;
        if (!status || !status.active) {
            if (consentBar && consentBar.parentNode) consentBar.parentNode.removeChild(consentBar);
            consentBar = null;
            return;
        }
        if (!consentBar) {
            consentBar = document.createElement('div');
            consentBar.className = 'djust-mcp-consent-bar';
            consentBar.setAttribute('role', 'status');
            const label = document.createElement('span');
            label.className = 'djust-mcp-consent-label';
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.textContent = 'Revoke agent control';
            btn.addEventListener('click', function () {
                socket._sendConsentDecision({ decision: 'revoke' });
            });
            consentBar.appendChild(label);
            consentBar.appendChild(btn);
            document.body.insertBefore(consentBar, document.body.firstChild);
        }
        const label = consentBar.querySelector('.djust-mcp-consent-label');
        if (label) {
            label.textContent = 'AI agent control active (scope: ' + String(status.scope || 'click') + ')';
        }
    }

    function showConsentDialog(socket, req) {
        if (!document.body || !req || !req.request_id) return;
        if (consentDialog && consentDialog.parentNode) {
            try { consentDialog.close(); } catch (_) {}
            consentDialog.parentNode.removeChild(consentDialog);
        }
        const dialog = document.createElement('dialog');
        dialog.className = 'djust-mcp-consent';
        const titleId = 'djust-mcp-consent-title';
        dialog.setAttribute('aria-labelledby', titleId);

        const heading = document.createElement('h1');
        heading.id = titleId;
        heading.textContent = req.destructive
            ? 'Confirm destructive agent action'
            : 'Allow AI assistant to act on this view?';

        const summary = document.createElement('p');
        summary.textContent = 'Action: ' + String(req.action || '') + ' (scope: ' + String(req.scope || 'click') + ')';

        dialog.appendChild(heading);
        dialog.appendChild(summary);

        if (req.reason) {
            const reasonEl = document.createElement('p');
            reasonEl.textContent = 'Reason: ' + String(req.reason);
            dialog.appendChild(reasonEl);
        }

        if (req.params && Object.keys(req.params).length > 0) {
            const pre = document.createElement('pre');
            pre.textContent = JSON.stringify(req.params, null, 2);
            dialog.appendChild(pre);
        }

        const form = document.createElement('form');
        form.method = 'dialog';
        const actions = document.createElement('div');
        actions.className = 'djust-mcp-consent-actions';

        // Place Deny first in DOM order so dialog.showModal() focuses the safe
        // action by default without setting the HTML `autofocus` attribute
        // (which Chromium logs as an error inside cross-origin sandboxed iframes).
        const denyBtn = document.createElement('button');
        denyBtn.type = 'submit';
        denyBtn.value = 'deny';
        denyBtn.textContent = 'Deny';

        const onceBtn = document.createElement('button');
        onceBtn.type = 'submit';
        onceBtn.value = 'allow_once';
        onceBtn.textContent = 'Allow once';

        actions.appendChild(denyBtn);
        actions.appendChild(onceBtn);

        if (!req.destructive) {
            const sessionBtn = document.createElement('button');
            sessionBtn.type = 'submit';
            sessionBtn.value = 'allow_session';
            sessionBtn.textContent = 'Allow for 5 min';
            actions.appendChild(sessionBtn);
        }

        form.appendChild(actions);
        dialog.appendChild(form);

        let settled = false;
        function submitDecision(choice) {
            if (settled) return;
            settled = true;
            const decision = choice === 'allow_once' || choice === 'allow_session' ? choice : 'deny';
            socket._sendConsentDecision({
                request_id: req.request_id,
                decision: decision,
            });
            if (dialog.parentNode) dialog.parentNode.removeChild(dialog);
            if (consentDialog === dialog) consentDialog = null;
        }

        dialog.addEventListener('close', function () {
            const chosen = dialog.returnValue;
            dialog.returnValue = '';
            submitDecision(chosen);
        });

        // In sandboxes without allow-forms, native <form method="dialog"> submit
        // can be intercepted; handle button clicks cleanly as well.
        actions.addEventListener('click', function (ev) {
            const btn = ev.target instanceof Element && ev.target.closest('button');
            if (!btn) return;
            ev.preventDefault();
            if (typeof dialog.close === 'function' && dialog.open) {
                dialog.close(btn.value);
            } else {
                submitDecision(btn.value);
            }
        });

        document.body.appendChild(dialog);
        consentDialog = dialog;
        if (typeof dialog.showModal === 'function') {
            dialog.showModal();
        } else {
            dialog.setAttribute('open', '');
        }
    }

    // ------------------------------------------------------------------
    // Binary -> base64 encoding for chunked uploads
    // ------------------------------------------------------------------
    function bytesToBase64(bytes) {
        const chunkSize = 0x8000;
        let binary = '';
        for (let i = 0; i < bytes.length; i += chunkSize) {
            binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
        }
        return btoa(binary);
    }

    const sockets = new Set();

    function onRequest(message) {
        if (message.method === 'ping') {
            post({ id: message.id, result: {} });
        } else if (message.method === 'ui/resource-teardown') {
            const closing = Array.from(sockets, function (socket) { return socket._shutdown(); });
            Promise.all(closing).then(function () { post({ id: message.id, result: {} }); });
        } else {
            post({ id: message.id, error: { code: -32601, message: 'Method not found' } });
        }
    }

    function onNotification(message) {
        const params = message.params || {};
        if (message.method === 'ui/notifications/tool-input') {
            resolveArguments(params.arguments || {});
        } else if (message.method === 'ui/notifications/host-context-changed') {
            applyHostContext(params);
        } else if (
            message.method === 'ui/notifications/resource-updated' ||
            message.method === 'notifications/resources/updated'
        ) {
            // Server pushed new frames via MCP resource subscription: drain immediately.
            sockets.forEach(function (socket) { socket._onPushNotice(params.uri); });
        }
    }

    window.addEventListener('message', function (event) {
        const message = event.data;
        if (event.source !== host || !message || message.jsonrpc !== '2.0') return;
        if (message.method) {
            if (message.id === undefined) onNotification(message);
            else onRequest(message);
            return;
        }
        const call = calls.get(message.id);
        if (!call) return;
        calls.delete(message.id);
        if (message.error) call.reject(new Error(message.error.message || 'request failed'));
        else call.resolve(message.result);
    });

    // ------------------------------------------------------------------
    // The WebSocket stand-in
    // ------------------------------------------------------------------
    function callSocketTool(payload) {
        return request('tools/call', { name: config.socketTool, arguments: payload }).then(function (result) {
            const text = result && result.content && result.content[0] && result.content[0].text;
            if (!result || result.isError) throw new Error(text || 'tool call failed');
            return JSON.parse(text);
        });
    }

    class McpAppSocket {
        constructor(url) {
            this.url = url;
            this.readyState = CONNECTING;
            this.onopen = this.onmessage = this.onclose = this.onerror = null;
            this._connection = '';
            this._streamUri = '';
            this._outgoing = [];
            this._calling = false;
            this._waiting = false;
            this._pollTimer = null;
            this._pushEnabled = Boolean(config.push);
            this._lastSeq = 0;
            this._pendingBySeq = new Map();
            sockets.add(this);
            toolArguments.then((args) => this._call({ arguments: args }, false));
        }

        send(data) {
            if (this.readyState === CONNECTING) throw new Error('The socket is still connecting');
            if (this.readyState !== OPEN) return;
            if (typeof data === 'string') {
                this._outgoing.push(data);
                this._pump();
                return;
            }
            if (config.allowUploads === false) {
                console.error('[djust] File uploads are disabled for this MCP App.');
                return;
            }
            if (data instanceof ArrayBuffer) {
                this._outgoing.push(BINARY_PREFIX + bytesToBase64(new Uint8Array(data)));
                this._pump();
                return;
            }
            if (ArrayBuffer.isView(data)) {
                const view = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
                this._outgoing.push(BINARY_PREFIX + bytesToBase64(view));
                this._pump();
                return;
            }
            if (typeof Blob !== 'undefined' && data instanceof Blob && typeof data.arrayBuffer === 'function') {
                data.arrayBuffer().then((buf) => {
                    if (this.readyState !== OPEN) return;
                    this._outgoing.push(BINARY_PREFIX + bytesToBase64(new Uint8Array(buf)));
                    this._pump();
                });
                return;
            }
            console.error('[djust] Unsupported binary payload in MCP App socket.');
        }

        _sendConsentDecision(payload) {
            if (this.readyState !== OPEN) return;
            this._outgoing.push(JSON.stringify(Object.assign({ type: 'mcp_consent_decision' }, payload)));
            this._pump();
        }

        close() {
            this._shutdown();
            setTimeout(() => this._closed(1000, true), 0);
        }

        _onPushNotice(uri) {
            if (this.readyState !== OPEN || !this._connection) return;
            if (uri && this._streamUri && uri !== this._streamUri && !uri.startsWith('ui://djust/')) return;
            if (!this._calling && !this._waiting) {
                this._call({ connection: this._connection, frames: [] }, false);
            }
        }

        // One active exchange call at a time (a parked push-wait call does NOT
        // block user sends: the server wakes the parked wait immediately).
        _pump() {
            if (this._calling || this.readyState !== OPEN || !this._outgoing.length) return;
            this._call({ connection: this._connection, frames: this._outgoing.splice(0) }, false);
        }

        _startPushWait() {
            if (this._waiting || this._calling || this.readyState !== OPEN || !this._connection) return;
            this._waiting = true;
            this._call({ connection: this._connection, frames: [], wait_ms: DEFAULT_WAIT_MS }, true);
        }

        _call(payload, isWait) {
            if (this.readyState === CLOSED) return;
            clearTimeout(this._pollTimer);
            if (!isWait) this._calling = true;
            callSocketTool(payload).then((reply) => {
                if (isWait) this._waiting = false;
                else this._calling = false;
                this._receive(reply, isWait);
            }, (error) => {
                if (isWait) this._waiting = false;
                else this._calling = false;
                // A lost reply may have held a patch: only a new connection
                // (the client's own reconnect) is sure to be in step again.
                if (this.onerror && this.readyState !== CLOSED) this.onerror(error);
                this._closed(1006, false);
            });
        }

        _handleBridgePushEvent(evName, payload) {
            if (evName === 'djust:mcp_context') {
                publishModelContext(payload);
                return true;
            }
            if (evName === 'djust:mcp_message') {
                sendChatMessage(payload);
                return true;
            }
            if (evName === 'djust:mcp_consent_request') {
                showConsentDialog(this, payload);
                return true;
            }
            if (evName === 'djust:mcp_consent_status') {
                updateConsentBar(this, payload);
                return true;
            }
            return false;
        }

        _deliverFrames(frames) {
            for (const frame of frames) {
                if (this.readyState !== OPEN) break;
                let outgoing = frame;
                let intercepted = false;
                if (typeof frame === 'string' && frame.indexOf('djust:mcp_') !== -1) {
                    try {
                        const parsed = JSON.parse(frame);
                        if (parsed && parsed.type === 'push_event') {
                            intercepted = this._handleBridgePushEvent(parsed.event, parsed.payload);
                        } else if (parsed && Array.isArray(parsed.effects)) {
                            const kept = [];
                            let stripped = false;
                            for (const eff of parsed.effects) {
                                if (
                                    eff &&
                                    (eff.kind === 'push_event' || eff.type === 'push_event') &&
                                    this._handleBridgePushEvent(eff.event, eff.payload)
                                ) {
                                    stripped = true;
                                } else {
                                    kept.push(eff);
                                }
                            }
                            if (stripped) {
                                parsed.effects = kept;
                                outgoing = JSON.stringify(parsed);
                            }
                        }
                    } catch (_) {
                        // Fall through to ordinary delivery.
                    }
                }
                if (!intercepted && this.onmessage) {
                    this.onmessage({ type: 'message', data: outgoing });
                }
            }
        }

        _receive(reply, isWait) {
            if (this.readyState === CLOSED) {
                // Closed while the opening call was in flight.
                if (reply.connection) callSocketTool({ connection: reply.connection, close: true }).catch(function () {});
                return;
            }
            if (reply.connection) this._connection = reply.connection;
            if (reply.streamUri) this._streamUri = reply.streamUri;
            if (typeof reply.push === 'boolean') this._pushEnabled = reply.push;

            if (this.readyState === CONNECTING && this._connection) {
                this.readyState = OPEN;
                if (this.onopen) this.onopen({ type: 'open' });
            }

            // Deliver frames in strict server sequence order if seq is supplied.
            const frames = Array.isArray(reply.frames) ? reply.frames : [];
            if (frames.length) {
                if (typeof reply.seq === 'number' && reply.seq > 0) {
                    if (reply.seq <= this._lastSeq) {
                        // Duplicate/stale batch already delivered.
                    } else if (reply.seq === this._lastSeq + 1 || !this._waiting) {
                        this._lastSeq = reply.seq;
                        this._deliverFrames(frames);
                        while (this._pendingBySeq.has(this._lastSeq + 1)) {
                            const nextSeq = this._lastSeq + 1;
                            const queued = this._pendingBySeq.get(nextSeq);
                            this._pendingBySeq.delete(nextSeq);
                            this._lastSeq = nextSeq;
                            this._deliverFrames(queued);
                        }
                    } else {
                        this._pendingBySeq.set(reply.seq, frames);
                    }
                } else {
                    this._deliverFrames(frames);
                }
            }

            if (reply.modelContext) {
                publishModelContext(reply.modelContext);
            }

            if (reply.closed !== null && reply.closed !== undefined) {
                this._closed(reply.closed, reply.closed !== 1006);
            } else if (this._outgoing.length) {
                this._pump();
            } else if (this._pushEnabled && this.readyState === OPEN && !isWait && !this._waiting && reply.poll === null) {
                this._startPushWait();
            } else if (this._pushEnabled && this.readyState === OPEN && isWait && !this._calling) {
                this._startPushWait();
            } else if (reply.poll !== null && reply.poll !== undefined && this.readyState === OPEN) {
                this._pollTimer = setTimeout(() => {
                    if (!this._calling && !this._waiting) {
                        this._call({ connection: this._connection, frames: [] }, false);
                    }
                }, reply.poll);
            }
        }

        _closed(code, wasClean) {
            sockets.delete(this);
            clearTimeout(this._pollTimer);
            this._waiting = false;
            this.readyState = CLOSED;
            updateConsentBar(this, null);
            const handler = this.onclose;
            this.onclose = null;
            if (handler) handler({ type: 'close', code: code, reason: '', wasClean: wasClean });
        }

        /** Tell the server the page is done with the view. */
        _shutdown() {
            const connection = this._connection;
            this.readyState = CLOSED;
            this._connection = '';
            this._waiting = false;
            updateConsentBar(this, null);
            if (!connection) return Promise.resolve();
            return callSocketTool({ connection: connection, close: true }).catch(function () {});
        }
    }
    McpAppSocket.CONNECTING = CONNECTING;
    McpAppSocket.OPEN = OPEN;
    McpAppSocket.CLOSING = 2;
    McpAppSocket.CLOSED = CLOSED;

    window.WebSocket = McpAppSocket;
    // Without it the client does not try its SSE transport, which the sandbox blocks.
    window.EventSource = undefined;
    // In an opaque origin merely reading it throws, which would end the client's start-up.
    Object.defineProperty(navigator, 'serviceWorker', { value: undefined, configurable: true });

    // ------------------------------------------------------------------
    // The page in the chat
    // ------------------------------------------------------------------
    document.addEventListener('click', function (event) {
        const link = event.target instanceof Element && event.target.closest('a[href]');
        if (!link || event.defaultPrevented || !/^https?:/i.test(link.getAttribute('href'))) return;
        event.preventDefault();
        request('ui/open-link', { url: link.href }).catch(function () {});
    });

    // A sandbox without allow-forms drops a submission before its `submit` event,
    // and dj-submit needs only the event. (Enter in a field clicks the button too.)
    document.addEventListener('click', function (event) {
        const button = event.target instanceof Element && event.target.closest('button, input');
        if (!button || event.defaultPrevented || !button.form || button.type !== 'submit') return;
        if (button.form.method === 'dialog') return;
        event.preventDefault();
        const form = button.form;
        if (!form.noValidate && !button.formNoValidate && !form.reportValidity()) return;
        form.dispatchEvent(new SubmitEvent('submit', { bubbles: true, cancelable: true, submitter: button }));
    });

    request('ui/initialize', {
        protocolVersion: '2026-01-26',
        appInfo: { name: 'djust', version: '2' },
        appCapabilities: {},
    }).then(function (result) {
        applyHostContext(result && result.hostContext);
        post({ method: 'ui/notifications/initialized' });
        if (typeof ResizeObserver === 'undefined') return;
        let last = '';
        new ResizeObserver(function () {
            const box = document.documentElement.getBoundingClientRect();
            const size = { width: Math.ceil(box.width), height: Math.ceil(box.height) };
            if (last === size.width + 'x' + size.height) return;
            last = size.width + 'x' + size.height;
            post({ method: 'ui/notifications/size-changed', params: size });
        }).observe(document.documentElement);
    }).catch(function (error) {
        console.error('[djust] The chat client refused to start the app:', error);
    });
})();
