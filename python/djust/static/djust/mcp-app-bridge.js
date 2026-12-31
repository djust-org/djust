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
        else if (message.method === 'ui/notifications/tool-result') onToolResult(params);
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

    // ------------------------------------------------------------------
    // Images: the sandbox loads none by URL, but shows data: ones
    // ------------------------------------------------------------------
    // The client never sees the site's URLs. What it is given is rewritten
    // first, so the page asks the chat client's own origin for nothing.
    const images = new Map(); // a static file's URL -> its data: URI, or null
    const isStatic = (url) => !!config.staticUrl && url.startsWith(config.staticUrl);
    const isPath = (url) => url.startsWith('/') && !url.startsWith('//');

    function imageUrl(url, wanted) {
        if (!isPath(url)) return url;
        if (isStatic(url)) {
            if (images.get(url)) return images.get(url);
            if (!images.has(url)) wanted.add(url);
        }
        // Loaded from the site, where the app's `csp` allows it.
        return config.origin + url;
    }

    function imageAttribute(name, value, wanted) {
        if (name === 'src' || name === 'poster') return imageUrl(value.trim(), wanted);
        if (name === 'srcset') {
            return value.replace(/(^|,)(\s*)([^\s,][^\s]*)/g, function (_all, comma, space, url) {
                return comma + space + imageUrl(url, wanted);
            });
        }
        return value.replace(/url\(\s*(["']?)([^"')]+)\1\s*\)/gi, function (all, _quote, url) {
            const found = imageUrl(url.trim(), wanted);
            return found === url.trim() ? all : 'url("' + found + '")';
        });
    }

    const IMAGE_ATTRIBUTES = ['src', 'poster', 'srcset', 'style'];

    function rewriteHtml(html, wanted) {
        const holder = document.createElement('template'); // inert: loads nothing
        holder.innerHTML = html;
        let changed = false;
        for (const element of holder.content.querySelectorAll('[src], [poster], [srcset], [style]')) {
            for (const name of IMAGE_ATTRIBUTES) {
                const value = element.getAttribute(name);
                const found = value && imageAttribute(name, value, wanted);
                if (found && found !== value) {
                    element.setAttribute(name, found);
                    changed = true;
                }
            }
        }
        return changed ? holder.innerHTML : html;
    }

    /** Rewrite, in place, every place a frame puts an image on the page. */
    function rewriteFrame(value, wanted) {
        if (!value || typeof value !== 'object') return;
        if (typeof value.html === 'string') value.html = rewriteHtml(value.html, wanted);
        if (value.type === 'SetAttr' && IMAGE_ATTRIBUTES.includes(value.key) && typeof value.value === 'string') {
            value.value = imageAttribute(value.key, value.value, wanted);
        }
        if (value.tag && value.attrs) {
            for (const name of IMAGE_ATTRIBUTES) {
                if (typeof value.attrs[name] === 'string') {
                    value.attrs[name] = imageAttribute(name, value.attrs[name], wanted);
                }
            }
        }
        for (const child of Object.values(value)) rewriteFrame(child, wanted);
    }

    const NAMES_AN_IMAGE = /(src|poster|srcset|style|url\()/i;

    /** The frame as the client is to get it; a promise when files must be fetched first. */
    function prepare(text, connection) {
        if (!NAMES_AN_IMAGE.test(text)) return text;
        const wanted = new Set();
        const rewritten = function () {
            const frame = JSON.parse(text);
            rewriteFrame(frame, wanted);
            return JSON.stringify(frame);
        };
        const first = rewritten();
        return wanted.size ? fetchImages(Array.from(wanted), connection).then(rewritten) : first;
    }

    function fetchImages(urls, connection) {
        return callSocketTool({ connection: connection, assets: urls }).then(function (reply) {
            const answered = urls.filter(function (url) { return url in reply.assets; });
            for (const url of answered) images.set(url, reply.assets[url]);
            const rest = urls.filter(function (url) { return !images.has(url); });
            // A reply holds as much as fits; none at all: the view is closed.
            if (rest.length && answered.length) return fetchImages(rest, connection);
        }).catch(function (error) {
            // A page without its images is better than none.
            console.error('[djust] Images could not be loaded:', error);
            for (const url of urls) if (!images.has(url)) images.set(url, null);
        });
    }

    // How updates nobody clicked for arrive: one tool call stays open until the
    // server has something to say. A click must then travel in a second call.
    // Not every host runs two at once, so waits start short, and get long once
    // a click was answered during one. If one had to queue instead, or the host
    // gave up on the call, the page polls from then on.
    const FIRST_WAIT_MS = 2000, LONG_WAIT_MS = 25000, QUEUED_MS = 500;
    let concurrent; // true or false once known

    // Of an upload, in one call. As Base64 it stays under 1 MB, what web servers
    // and MCP servers commonly accept as a request.
    const MAX_CALL_BYTES = 512 * 1024;

    function base64(buffer) {
        const bytes = new Uint8Array(buffer);
        let text = '';
        // In steps: a call takes only so many arguments.
        for (let i = 0; i < bytes.length; i += 8192) {
            text += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
        }
        return btoa(text);
    }

    class McpAppSocket {
        constructor(url) {
            this.url = url;
            this.readyState = CONNECTING;
            this.onopen = this.onmessage = this.onclose = this.onerror = null;
            this._connection = '';
            this._outgoing = [];
            this._inFlight = 0;
            this._sentAt = 0; // when the call that carries frames left; 0: none is out
            this._waiting = false;
            this._pollTimer = null;
            // Two replies can cross. Frames are numbered, and delivered in order;
            // the epoch grows when the view moved to another server process,
            // which starts numbering anew.
            this._epoch = 0;
            this._next = 0;
            this._early = new Map();
            this._latest = null;
            this._opened = false;
            this._resend = false;
            this._fetching = null; // while the images of a frame are on their way
            sockets.add(this);
            toolArguments.then((args) => this._send({ arguments: args }));
        }

        send(data) {
            if (this.readyState === CONNECTING) throw new Error('The socket is still connecting');
            if (this.readyState !== OPEN) return;
            this._outgoing.push(data);
            this._pump();
        }

        /** The bytes of an upload that wait here or are on their way. */
        get bufferedAmount() {
            return this._outgoing.reduce((sum, data) => sum + (data.byteLength || 0), this._inFlight);
        }

        close() {
            this._shutdown();
            setTimeout(() => this._closed(1000, true), 0);
        }

        // One call with frames at a time: a host may run calls in any order.
        // Frames sent meanwhile travel together in the next one.
        _pump() {
            if (this._sentAt || this.readyState !== OPEN || !this._outgoing.length) return;
            this._send(this._payload({ frames: this._takeOutgoing() }));
        }

        /** The frames of the next call: as many as fit, and at least one. */
        _takeOutgoing() {
            let size = 0, count = 0;
            for (const data of this._outgoing) {
                size += data.byteLength || 0;
                if (count && size > MAX_CALL_BYTES) break;
                count += 1;
            }
            const taken = this._outgoing.splice(0, count);
            this._inFlight = taken.reduce((sum, data) => sum + (data.byteLength || 0), 0);
            return taken.map((data) => (typeof data === 'string' ? data
                : JSON.stringify({ type: 'upload_frame', data: base64(data) })));
        }

        _payload(fields) {
            return Object.assign({ connection: this._connection, seen: [this._epoch, this._next] }, fields);
        }

        _send(payload) {
            if (this.readyState === CLOSED) return;
            clearTimeout(this._pollTimer);
            this._sentAt = Date.now();
            callSocketTool(payload).then((reply) => {
                this._sentAt = 0;
                this._inFlight = 0;
                this._receive(reply);
            }, (error) => this._lost(error));
        }

        _lost(error) {
            // Its frames may have run, or not: only a new connection (the
            // client's own reconnect) is sure to be in step again.
            this._sentAt = 0;
            if (this.onerror && this.readyState !== CLOSED) this.onerror(error);
            this._closed(1006, false);
        }

        _wait() {
            const started = Date.now();
            this._waiting = true;
            callSocketTool(this._payload({ wait: concurrent ? LONG_WAIT_MS : FIRST_WAIT_MS })).then((reply) => {
                this._waiting = false;
                if (reply.ended === 'call') {
                    concurrent = true;
                } else if (reply.ended === 'timeout' && this._sentAt >= started && Date.now() - this._sentAt > QUEUED_MS) {
                    concurrent = false;
                }
                this._receive(reply);
            }, () => {
                // It carried nothing, and the server keeps what the page has
                // not confirmed: ask again, with calls that return at once.
                this._waiting = false;
                concurrent = false;
                if (!this._sentAt) this._send(this._payload({ frames: this._takeOutgoing(), resend: true }));
                else this._resend = true;
            });
        }

        _receive(reply) {
            const opening = !this._opened;
            this._opened = true;
            if (this.readyState === CLOSED) {
                // Closed while the opening call was in flight.
                if (opening && reply.connection) {
                    callSocketTool({ connection: reply.connection, close: true }).catch(function () {});
                }
                return;
            }
            // From the process the view has left since.
            if (reply.epoch < this._epoch) return this._continue();
            if (this.readyState === CONNECTING && reply.connection) {
                this._connection = reply.connection;
                this.readyState = OPEN;
                if (viewId) this._outgoing.push(JSON.stringify({ type: 'view_id', id: viewId }));
                if (this.onopen) this.onopen({ type: 'open' });
            }
            if (reply.epoch > this._epoch) {
                this._epoch = reply.epoch;
                this._next = 0;
                this._early.clear();
                this._latest = null;
            }
            reply.frames.forEach((frame, i) => {
                if (reply.first + i >= this._next) this._early.set(reply.first + i, frame);
            });
            while (this.readyState === OPEN && this._early.has(this._next)) {
                const frame = this._early.get(this._next);
                this._early.delete(this._next++);
                if (BRIDGE_MESSAGE.test(frame)) this._deliver(frame, onBridgeMessage);
                else this._deliver(prepare(frame, this._connection));
            }
            const next = () => {
                if (this.readyState === CLOSED) return;
                if (reply.closed !== null) this._closed(reply.closed, reply.closed !== 1006);
                else this._continue(reply);
            };
            if (this._fetching) this._fetching.then(next);
            else next();
        }

        /** Hand the client a frame, or the promise of one; in order either way. */
        _deliver(frame, handler) {
            const give = (data) => {
                if (handler) handler(JSON.parse(data));
                else if (this.readyState === OPEN && this.onmessage) this.onmessage({ type: 'message', data: data });
            };
            if (!this._fetching && typeof frame === 'string') return give(frame);
            const turn = (this._fetching || Promise.resolve()).then(() => frame).then(give).then(() => {
                if (this._fetching === turn) this._fetching = null;
            });
            this._fetching = turn;
        }

        /** What comes after a reply: the frames that wait, or the next look for updates. */
        _continue(reply) {
            if (this.readyState !== OPEN) return;
            // The newest one says whether more is due, not the last to arrive.
            const age = (r) => (r ? r.first + r.frames.length : -1);
            if (reply && age(reply) >= age(this._latest) + (reply.ended === 'call')) this._latest = reply;
            clearTimeout(this._pollTimer);
            if (this._sentAt) return; // its reply continues
            if (this._resend) {
                this._resend = false;
                this._send(this._payload({ frames: this._takeOutgoing(), resend: true }));
            } else if (this._outgoing.length) {
                this._pump();
            } else if (!this._waiting && this._latest.wait && concurrent !== false) {
                this._wait();
            } else if (!this._waiting && this._latest.poll !== null) {
                this._pollTimer = setTimeout(() => {
                    if (!this._sentAt) this._send(this._payload({ frames: [] }));
                }, this._latest.poll);
            }
        }

        _closed(code, wasClean) {
            sockets.delete(this);
            closeRequest();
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
    // Navigation. The page has no URL and no history: the server keeps the URL
    // its view sees, works out where a link leads, and says what to do.
    const BRIDGE_MESSAGE = /^\{"type": ?"mcp_app"/;

    function tellServer(message) {
        for (const socket of sockets) {
            if (socket.readyState === OPEN) {
                socket.send(JSON.stringify(message));
                return;
            }
        }
    }

    function navigate(how, to, params) {
        tellServer({ type: 'navigate', how: how, to: to, params: params });
    }

    function onBridgeMessage(message) {
        if (message.do === 'open') {
            request('ui/open-link', { url: message.url }).catch(function () {});
        } else if (message.do === 'ask') {
            showRequest(message);
        } else if (message.do === 'settled') {
            onSettled(message);
        } else if (message.do === 'mount') {
            // What the client's own live_redirect does once it knows the view.
            window.scrollTo(0, 0);
            window.djust.liveViewInstance.liveRedirectMount({
                type: 'live_redirect_mount', view: message.view, url: message.url, params: message.params,
            });
        }
    }

    document.addEventListener('DOMContentLoaded', function () {
        const navigation = window.djust && window.djust.navigation;
        if (!navigation) return;
        // What a view asks for. The server has noted a live_patch already.
        navigation.handleNavigation = function (command) {
            if (command.action === 'live_redirect') navigate('redirect', command.path, command.params);
        };
    });

    const closest = (event, selector) => event.target instanceof Element && event.target.closest(selector);
    const modified = (event) => event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
    const isField = (element) => /^(SELECT|INPUT)$/.test(element.tagName);

    // dj-patch and dj-navigate: before the client's own handlers, which need a URL.
    document.addEventListener('click', function (event) {
        const element = closest(event, '[dj-patch], [dj-navigate]');
        if (!element || modified(event) || isField(element)) return;
        const patch = element.hasAttribute('dj-patch');
        const to = element.getAttribute(patch ? 'dj-patch' : 'dj-navigate') || (patch && element.getAttribute('href'));
        if (!to) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        navigate(patch && !element.hasAttribute('dj-patch-reload') ? 'patch' : 'redirect', to);
    }, true);
    document.addEventListener('change', function (event) {
        const element = closest(event, '[dj-patch]');
        if (!element || !isField(element)) return;
        event.stopImmediatePropagation();
        navigate('patch', element.getAttribute('dj-patch').replace(/\{value\}/g, encodeURIComponent(element.value)));
    }, true);

    // ------------------------------------------------------------------
    // What the model asks for: the user of this page decides
    // ------------------------------------------------------------------
    // How long the buttons do nothing at first: a click or key meant for the
    // page must not land on a request that has just appeared under it.
    const SETTLE_MS = 700;
    const MAX_TEXT = 4000;
    let viewId = '';        // the id the model knows this view by
    let shownRequest = null;    // the request on the screen: {id, dialog}
    let canUpdateContext = false;

    /** The first line of the tool's text, which the server wrote, names the view. */
    function onToolResult(result) {
        const text = result.content && result.content[0] && result.content[0].text;
        const found = config.actions && /^View id: ([\w-]{22})\n/.exec(text || '');
        if (!found) return;
        viewId = found[1];
        tellServer({ type: 'view_id', id: viewId });
    }

    function closeRequest() {
        if (!shownRequest) return;
        shownRequest.dialog.remove();
        document.documentElement.style.minHeight = '';
        shownRequest = null;
    }

    function element(tag, style, text) {
        const made = document.createElement(tag);
        made.style.cssText = style;
        if (text !== undefined) made.textContent = text; // the model's words: never as HTML
        return made;
    }

    /** Beside the view's own HTML, which updates replace, and above it. */
    function showRequest(message) {
        closeRequest();
        // It scrolls with the page and hides nothing: the buttons come after all
        // that is asked, however long the model made it.
        const dialog = element('dialog', 'box-sizing:border-box;width:min(32rem,calc(100% - 24px));max-height:none;'
            + 'position:absolute;inset:0 0 auto 0;margin:12px auto;padding:16px;border:1px solid #888;border-radius:8px;font:14px/1.4 system-ui;'
            + 'background:Canvas;color:CanvasText');
        const title = element('h2', 'margin:0 0 4px;font-size:16px', message.title);
        title.id = 'djust-mcp-request';
        dialog.setAttribute('aria-labelledby', title.id);
        dialog.append(title, element('p', 'margin:0 0 12px', 'The assistant asks to do this. Nothing happens unless you approve.'));
        if (message.params.length) {
            const list = element('dl', 'margin:0 0 12px');
            for (const [name, value] of message.params) {
                // On its own, whatever direction or line breaks the value has.
                list.append(element('dt', 'font-weight:600', name),
                    element('dd', 'margin:0 0 6px;white-space:pre-wrap;overflow-wrap:anywhere;unicode-bidi:isolate', value));
            }
            dialog.append(list);
        }
        const shownAt = Date.now();
        const button = (text, approved) => {
            const made = element('button', 'font:inherit;padding:6px 14px;margin-right:8px;cursor:pointer', text);
            made.type = 'button';
            made.addEventListener('click', function (event) {
                event.stopPropagation(); // not the page's
                if (Date.now() - shownAt < SETTLE_MS) return;
                closeRequest();
                tellServer({ type: 'action_answer', id: message.id, approved: approved });
            });
            return made;
        };
        const decline = button('Decline', false);
        dialog.append(decline, button('Approve', true));
        dialog.addEventListener('cancel', function (event) { // the Escape key
            event.preventDefault();
            decline.click();
        });
        document.body.append(dialog);
        shownRequest = { id: message.id, dialog: dialog };
        if (dialog.showModal) dialog.showModal();
        window.scrollTo(0, 0);
        decline.focus({ preventScroll: true });
        // The chat client sizes the frame by the page: make room for all of it.
        document.documentElement.style.minHeight = dialog.offsetHeight + 24 + 'px';
    }

    function onSettled(message) {
        if (shownRequest && shownRequest.id === message.id) closeRequest();
        setTimeout(function () { // once the page shows what it did
            let told = message.text;
            if (message.ran) { // a user who declined shares nothing
                const root = document.querySelector('[dj-root], [dj-view]') || document.body;
                const text = (root.innerText || root.textContent || '').trim().slice(0, MAX_TEXT);
                tellServer({ type: 'action_shown', id: message.id, text: text });
                told += '\n\nThe page now shows:\n' + text;
            }
            if (message.late && canUpdateContext) {
                request('ui/update-model-context', { content: [{ type: 'text', text: told }] }).catch(function () {});
            }
        }, 50);
    }

    // Plain links.
    document.addEventListener('click', function (event) {
        const link = closest(event, 'a[href]');
        if (!link || event.defaultPrevented) return;
        const href = link.getAttribute('href').trim();
        if (!href || href.startsWith('#') || (/^[a-z][a-z0-9+.-]*:/i.test(href) && !/^https?:/i.test(href))) return;
        event.preventDefault();
        const outside = modified(event) || link.hasAttribute('download') || link.closest('[data-no-navigate]')
            || (link.target && link.target !== '_self') || link.relList.contains('external');
        if (/^https?:/i.test(href) && !href.startsWith(config.origin + '/')) {
            request('ui/open-link', { url: link.href }).catch(function () {});
        } else {
            navigate(outside ? 'open' : 'link', href);
        }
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
        canUpdateContext = !!(result && result.hostCapabilities && result.hostCapabilities.updateModelContext);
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
