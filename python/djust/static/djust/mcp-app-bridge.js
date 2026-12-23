/*
 * djust in an MCP App (experimental): a WebSocket stand-in for the sandbox an
 * AI chat client shows an app in. Loaded before the djust client, only by the
 * page djust.mcp.apps serves.
 *
 * The sandbox allows no connection of its own. Each frame the client "sends"
 * is carried by an MCP tools/call through the host, and the call's result
 * brings back the frames the server answered with.
 */
(function () {
    const config = JSON.parse(document.getElementById('djust-mcp-app').textContent);
    const host = window.parent;
    const CONNECTING = 0, OPEN = 1, CLOSED = 3;

    // ------------------------------------------------------------------
    // JSON-RPC with the host, over postMessage
    // ------------------------------------------------------------------
    let lastId = 0;
    const calls = new Map();

    function post(message) {
        // The host's origin is not known to the page. What is posted here is
        // meant for whoever embeds it, and nothing else can receive it.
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
        if (message.method === 'ui/notifications/tool-input') resolveArguments(params.arguments || {});
        else if (message.method === 'ui/notifications/host-context-changed') applyHostContext(params);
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
            this._outgoing = [];
            this._calling = false;
            this._pollTimer = null;
            sockets.add(this);
            toolArguments.then((args) => this._call({ arguments: args }));
        }

        send(data) {
            if (this.readyState === CONNECTING) throw new Error('The socket is still connecting');
            if (this.readyState !== OPEN) return;
            if (typeof data !== 'string') {
                console.error('[djust] File uploads are not available in an MCP App.');
                return;
            }
            this._outgoing.push(data);
            this._pump();
        }

        close() {
            this._shutdown();
            setTimeout(() => this._closed(1000, true), 0);
        }

        // One call at a time: a host may run calls concurrently, and patches
        // only apply in the order the server made them. Frames sent meanwhile
        // travel together in the next call.
        _pump() {
            if (this._calling || this.readyState !== OPEN || !this._outgoing.length) return;
            this._call({ connection: this._connection, frames: this._outgoing.splice(0) });
        }

        _call(payload) {
            if (this.readyState === CLOSED) return;
            clearTimeout(this._pollTimer);
            this._calling = true;
            callSocketTool(payload).then((reply) => {
                this._calling = false;
                this._receive(reply);
            }, (error) => {
                this._calling = false;
                // A lost reply may have held a patch: only a new connection
                // (the client's own reconnect) is sure to be in step again.
                if (this.onerror && this.readyState !== CLOSED) this.onerror(error);
                this._closed(1006, false);
            });
        }

        _receive(reply) {
            if (this.readyState === CLOSED) {
                // Closed while the opening call was in flight.
                if (reply.connection) callSocketTool({ connection: reply.connection, close: true }).catch(function () {});
                return;
            }
            this._connection = reply.connection;
            if (this.readyState === CONNECTING && reply.connection) {
                this.readyState = OPEN;
                if (this.onopen) this.onopen({ type: 'open' });
            }
            for (const frame of reply.frames) {
                if (this.readyState === OPEN && this.onmessage) this.onmessage({ type: 'message', data: frame });
            }
            if (reply.closed !== null) {
                this._closed(reply.closed, reply.closed !== 1006);
            } else if (this._outgoing.length) {
                this._pump();
            } else if (reply.poll !== null && this.readyState === OPEN) {
                this._pollTimer = setTimeout(() => {
                    if (!this._calling) this._call({ connection: this._connection, frames: [] });
                }, reply.poll);
            }
        }

        _closed(code, wasClean) {
            sockets.delete(this);
            clearTimeout(this._pollTimer);
            this.readyState = CLOSED;
            const handler = this.onclose;
            this.onclose = null;
            if (handler) handler({ type: 'close', code: code, reason: '', wasClean: wasClean });
        }

        /** Tell the server the page is done with the view. */
        _shutdown() {
            const connection = this._connection;
            this.readyState = CLOSED;
            this._connection = '';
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
        event.preventDefault();
        const form = button.form;
        if (!form.noValidate && !button.formNoValidate && !form.reportValidity()) return;
        form.dispatchEvent(new SubmitEvent('submit', { bubbles: true, cancelable: true, submitter: button }));
    });

    request('ui/initialize', {
        protocolVersion: '2026-01-26',
        appInfo: { name: 'djust', version: '1' },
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
