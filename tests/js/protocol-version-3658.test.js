/**
 * #3658 (TC9 slice 3): the wire-protocol version and the self-reload.
 *
 * The client sends its protocol with every mount verb, on the SSE stream GET
 * and as the X-Djust-Protocol header of a fallback POST. When the server names
 * another protocol (connect, sse_connect, mount, the HTTP header, a 409, or a
 * `reload` frame with reason "protocol"), the page reloads once and clears the
 * service-worker caches. A second mismatch within 30 s does not reload: it
 * stops the transport and dispatches `djust:error` with `protocol_mismatch`.
 */

import { describe, it, expect, vi } from 'vitest';
import { JSDOM, VirtualConsole } from 'jsdom';
import fs from 'fs';
import { packManifest } from './_parameter_manifest.js';
import { PROTOCOL } from './_helpers.js';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

/** A page with the full bundle; `reloads` counts location.reload() calls. */
function page({ storage = true, websocket = true, contracts, connecting = false, body } = {}) {
    const virtualConsole = new VirtualConsole();
    const reloads = [];
    virtualConsole.on('jsdomError', (e) => {
        if (/navigation/.test(String(e.message))) reloads.push(e.message);
    });
    const dom = new JSDOM(
        '<!DOCTYPE html><html><head></head><body>'
        + (body || '<div dj-view="test.V" dj-root><button id="btn" dj-click="save">go</button></div>')
        + (contracts ? `<script type="application/json" data-djust-parameter-contracts>${JSON.stringify({view: 'test.V', contracts})}</script>` : '')
        + '</body></html>',
        { runScripts: 'dangerously', url: 'http://localhost/', pretendToBeVisual: true, virtualConsole }
    );
    const { window } = dom;
    const sent = [];
    const sockets = [];
    class MockWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor(url) {
            this.url = url;
            this.readyState = connecting ? MockWebSocket.CONNECTING : MockWebSocket.OPEN;
            sockets.push(this);
        }
        send(message) { sent.push(JSON.parse(message)); }
        close() { this.readyState = MockWebSocket.CLOSED; }
    }
    window.WebSocket = MockWebSocket;
    if (!websocket) window.DJUST_USE_WEBSOCKET = false;
    if (!storage) {
        Object.defineProperty(window, 'sessionStorage', {
            configurable: true,
            get() { throw new Error('SecurityError'); },
        });
    }
    window.console = { log() {}, warn() {}, debug() {}, info() {}, error() {} };
    window.eval(clientCode);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    const clearCaches = vi.fn(() => true);
    window.djust._sw = { clearCaches, applyMountMetadata() {} };
    const errors = [];
    window.addEventListener('djust:error', (e) => errors.push(e.detail));
    return { dom, window, sent, sockets, reloads, clearCaches, errors };
}

describe('the client names its protocol', () => {
    it('is the integer _protocol.py pins', () => {
        const { window } = page();
        expect(window.djust.PROTOCOL).toBe(PROTOCOL);
        expect(Number.isInteger(PROTOCOL)).toBe(true);
    });

    it('on every WebSocket mount verb, and on no other frame', () => {
        const { window, sent } = page();
        const lv = window.djust.liveViewInstance;
        lv.sendMessage({ type: 'mount', view: 'a.V' });
        lv.sendMessage({ type: 'mount_batch', views: [] });
        lv.sendMessage({ type: 'live_redirect_mount', view: 'a.W' });
        lv.sendMessage({ type: 'event', event: 'x', params: {} });
        expect(sent.map((f) => f.protocol)).toEqual([PROTOCOL, PROTOCOL, PROTOCOL, undefined]);
    });

    it('on the SSE stream GET and the SSE message POST', async () => {
        const { window } = page({ websocket: false });
        class EventSourceStub { constructor(url) { this.url = url; EventSourceStub.last = this; } close() {} }
        window.EventSource = EventSourceStub;
        const posts = [];
        window.fetch = vi.fn(async (url, init) => {
            posts.push(init);
            return { ok: true, status: 200, json: async () => ({}) };
        });
        const sse = new window.djust.LiveViewSSE();
        sse.connect('app.V', {});
        expect(new URL(EventSourceStub.last.url, 'http://localhost/').searchParams.get('protocol'))
            .toBe(String(PROTOCOL));
        sse.sendMessage({ type: 'mount', view: 'app.V' });
        await Promise.resolve();
        expect(posts[0].headers['X-Djust-Protocol']).toBe(String(PROTOCOL));
        expect(JSON.parse(posts[0].body).protocol).toBe(PROTOCOL);
    });

    it('as a header on the HTTP fallback POST', async () => {
        const { window } = page({ websocket: false });
        const posts = [];
        window.fetch = vi.fn(async (url, init) => {
            posts.push(init);
            return { ok: true, status: 200, headers: { get: () => null },
                json: async () => ({ type: 'render', effects: [] }) };
        });
        await window.djust.handleEvent('save', {});
        expect(posts[0].headers['X-Djust-Protocol']).toBe(String(PROTOCOL));
    });
});

describe('a server in another protocol', () => {
    it('reloads on a connect frame that names none, clearing the SW caches', async () => {
        const { window, reloads, clearCaches, sent } = page();
        await window.djust.liveViewInstance.handleMessage({ type: 'connect', session_id: 's' });
        expect(reloads).toHaveLength(1);
        expect(clearCaches).toHaveBeenCalledTimes(1);
        // The handshake was not acted on: no mount went out.
        expect(sent.filter((f) => f.type === 'mount')).toHaveLength(0);
    });

    it('reloads on a mount frame that names another protocol', async () => {
        const { window, reloads } = page();
        await window.djust.liveViewInstance.handleMessage(
            { type: 'mount', view: 'test.V', protocol: PROTOCOL + 1, html: '<p>x</p>' });
        expect(reloads).toHaveLength(1);
    });

    it('does not reload on a matching connect or mount', async () => {
        const { window, reloads } = page();
        const lv = window.djust.liveViewInstance;
        await lv.handleMessage({ type: 'connect', protocol: PROTOCOL, session_id: 's' });
        await lv.handleMessage({ type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1 });
        expect(reloads).toHaveLength(0);
    });

    it('reloads on an sse_connect that names another protocol', async () => {
        const { window, reloads } = page({ websocket: false });
        const sse = new window.djust.LiveViewSSE();
        await sse._handleMessageImpl({ type: 'sse_connect', protocol: PROTOCOL + 1, session_id: 's' });
        expect(reloads).toHaveLength(1);
    });

    it('reloads on an HTTP answer whose header names another protocol, without applying it', async () => {
        const { window, reloads } = page({ websocket: false });
        window.fetch = vi.fn(async () => ({
            ok: true, status: 200,
            headers: { get: (name) => (name === 'X-Djust-Protocol' ? String(PROTOCOL + 1) : null) },
            json: async () => ({ type: 'render', html: '<p id="gone">replaced</p>', effects: [] }),
        }));
        await window.djust.handleEvent('save', {});
        expect(reloads).toHaveLength(1);
        expect(window.document.getElementById('btn')).not.toBeNull();
    });

    it('reloads on the HTTP 409 protocol_mismatch envelope', async () => {
        const { window, reloads, errors } = page({ websocket: false });
        window.fetch = vi.fn(async () => ({
            ok: false, status: 409, headers: { get: () => null },
            json: async () => ({ type: 'error', code: 'protocol_mismatch', recoverable: false,
                error: 'This page is out of date. Reload to continue.' }),
        }));
        await window.djust.handleEvent('save', {});
        expect(reloads).toHaveLength(1);
        expect(errors).toHaveLength(0);
    });

    it('obeys a reload frame with reason "protocol" through the same guard', async () => {
        const { window, reloads, clearCaches } = page();
        await window.djust.liveViewInstance.handleMessage({ type: 'reload', reason: 'protocol', protocol: PROTOCOL + 1 });
        expect(reloads).toHaveLength(1);
        expect(clearCaches).toHaveBeenCalledTimes(1);
    });
});

describe('the loop guard', () => {
    it('a second mismatch within 30 s stops the transport and reports protocol_mismatch', async () => {
        const { window, reloads, errors } = page();
        const lv = window.djust.liveViewInstance;
        // The previous page load reloaded for the protocol a moment ago.
        window.sessionStorage.setItem('djust:protocol-reload', String(Date.now() - 1000));
        await lv.handleMessage({ type: 'connect', session_id: 's' });
        expect(reloads).toHaveLength(0);
        expect(lv.enabled).toBe(false);
        expect(errors.map((e) => e.code)).toEqual(['protocol_mismatch']);
    });

    it('reloads again once 30 s have passed', async () => {
        const { window, reloads } = page();
        window.sessionStorage.setItem('djust:protocol-reload', String(Date.now() - 31000));
        await window.djust.liveViewInstance.handleMessage({ type: 'connect', session_id: 's' });
        expect(reloads).toHaveLength(1);
        expect(Number(window.sessionStorage.getItem('djust:protocol-reload'))).toBeGreaterThan(Date.now() - 5000);
    });

    it('without sessionStorage, allows one reload per page load', async () => {
        const { window, reloads, errors } = page({ storage: false });
        const lv = window.djust.liveViewInstance;
        await lv.handleMessage({ type: 'connect', session_id: 's' });
        expect(reloads).toHaveLength(1);
        await lv.handleMessage({ type: 'connect', session_id: 's' });
        expect(reloads).toHaveLength(1);
        expect(errors.map((e) => e.code)).toEqual(['protocol_mismatch']);
    });
});

describe('close code 4409', () => {
    it('does not reconnect, and is not reported as an auth refusal', () => {
        const { window, sockets } = page();
        const lv = window.djust.liveViewInstance;
        lv.enabled = true;
        lv.ws = null;
        lv.connect();
        const socket = sockets[sockets.length - 1];
        const refusals = [];
        window.addEventListener('djust:auth-refused', (e) => refusals.push(e.detail));
        socket.onclose({ code: 4409, reason: 'protocol' });
        expect(lv.enabled).toBe(false);
        expect(window.document.body.hasAttribute('data-dj-reconnect-attempt')).toBe(false);
        expect(refusals).toHaveLength(0);
        const count = sockets.length;
        lv.connect();
        expect(sockets).toHaveLength(count);
    });

    function connected() {
        const ctx = page();
        const lv = ctx.window.djust.liveViewInstance;
        lv.enabled = true;
        lv.ws = null;
        lv.connect();
        return { ...ctx, lv, socket: ctx.sockets[ctx.sockets.length - 1] };
    }

    it('a bare 4409 (the server breaker tripped) goes through the loop guard: reload', () => {
        const { socket, reloads, errors } = connected();
        socket.onclose({ code: 4409, reason: '' });
        expect(reloads).toHaveLength(1);
        expect(errors).toHaveLength(0);
    });

    it('a bare 4409 soon after a protocol reload reports protocol_mismatch instead', () => {
        const { window, socket, reloads, errors } = connected();
        window.sessionStorage.setItem('djust:protocol-reload', String(Date.now() - 1000));
        socket.onclose({ code: 4409, reason: '' });
        expect(reloads).toHaveLength(0);
        expect(errors.map((e) => e.code)).toEqual(['protocol_mismatch']);
    });

    it('a 4409 after the reload frame on the same socket adds no second verdict', async () => {
        const { lv, socket, reloads, errors } = connected();
        await lv.handleMessage({ type: 'reload', reason: 'protocol', protocol: PROTOCOL });
        socket.onclose({ code: 4409, reason: '' });
        expect(reloads).toHaveLength(1);
        expect(errors).toHaveLength(0);
    });
});

describe('initial WebSocket mount (#4425)', () => {
    async function mounting(contracts) {
        const ctx = page({ contracts });
        const lv = ctx.window.djust.liveViewInstance;
        ctx.window.fetch = vi.fn(async () => ({
            ok: true, status: 200, headers: { get: () => null },
            json: async () => ({ type: 'render', effects: [] }),
        }));
        await lv.handleMessage({type: 'connect', protocol: PROTOCOL, session_id: 's'});
        expect(ctx.sent.filter(f => f.type === 'mount')).toHaveLength(1);
        return { ...ctx, lv };
    }

    it('waits for the page mount and submits once, without an HTTP write', async () => {
        const { dom, window, sent, lv } = await mounting();
        const save = window.djust.handleEvent('submit_form', { quantity: '4' });
        await Promise.resolve();
        expect(window.fetch).not.toHaveBeenCalled();
        expect(sent.filter(f => f.type === 'event')).toHaveLength(0);
        await lv.handleMessage({ type: 'mount', view: 'test.Sidebar', protocol: PROTOCOL, version: 1 });
        expect(sent.filter(f => f.type === 'event')).toHaveLength(0);
        await lv.handleMessage({ type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1 });
        const events = sent.filter(f => f.type === 'event');
        expect(events).toHaveLength(1);
        expect(events[0]).toMatchObject({event: 'submit_form', params: {quantity: '4'}});
        await lv.handleMessage({type: 'render', ref: events[0].ref, effects: []});
        await save;
        expect(window.fetch).not.toHaveBeenCalled();
        dom.window.close();
    });

    it('preserves the submitted form values across a delayed mount', async () => {
        const contracts = packManifest({ version: 1, owners: [{
            view_id: null, component_id: null,
            handlers: { save: { policy: 'strict', coerce_types: true, parameters: [
                { name: 'amount', type: 'str', kind: 'positional_or_keyword', required: true, reduced_checking: false },
            ] } },
        }] });
        const { dom, window, sent, lv } = await mounting(contracts);
        const root = window.document.querySelector('[dj-root]');
        root.innerHTML = '<form dj-submit="save"><input name="amount" value="6"></form>';
        root.querySelector('input').value = '4';
        root.querySelector('form').requestSubmit();
        expect(window.fetch).not.toHaveBeenCalled();
        await lv.handleMessage({ type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1, parameter_contracts: contracts });
        const events = sent.filter(f => f.type === 'event');
        expect(events).toHaveLength(1);
        expect(events[0]).toMatchObject({ event: 'save', params: { amount: '4' } });
        await lv.handleMessage({ type: 'render', ref: events[0].ref, effects: [] });
        expect(window.fetch).not.toHaveBeenCalled();
        dom.window.close();
    });

    it('falls back once if the socket drops before any event was sent', async () => {
        const { dom, window, sent, lv } = await mounting();
        const save = window.djust.handleEvent('save', {});
        expect(window.fetch).not.toHaveBeenCalled();
        lv.ws.close();
        lv.ws.onclose({code: 1006});
        await save;
        expect(window.fetch).toHaveBeenCalledTimes(1);
        expect(sent.some(f => f.type === 'event')).toBe(false);
        dom.window.close();
    });

    it('cancels a held edit when the server refuses access', async () => {
        const { dom, window, sent, lv } = await mounting();
        const save = window.djust.handleEvent('save', {});
        lv.ws.close();
        lv.ws.onclose({ code: 4403 });
        await save;
        expect(window.fetch).not.toHaveBeenCalled();
        expect(sent.some(f => f.type === 'event')).toBe(false);
        dom.window.close();
    });

    it('does not submit an outgoing page edit after intentional disconnect', async () => {
        const { dom, window, sent, lv } = await mounting();
        const save = window.djust.handleEvent('save', {});
        lv.disconnect();
        await save;
        expect(window.fetch).not.toHaveBeenCalled();
        expect(sent.some(f => f.type === 'event')).toBe(false);
        dom.window.close();
    });
});

describe('a page action before the mount answers (#4425 follow-up)', () => {
    const okFetch = () => vi.fn(async () => ({
        ok: true, status: 200, headers: { get: () => null },
        json: async () => ({ type: 'render', effects: [] }),
    }));
    const events = (sent) => sent.filter(f => f.type === 'event');

    it('holds an action while the socket is still connecting, then sends it once over the socket', async () => {
        const ctx = page({ connecting: true });
        const { window, sent, sockets } = ctx;
        const lv = window.djust.liveViewInstance;
        window.fetch = okFetch();
        const save = window.djust.handleEvent('save', { n: '4' });
        await Promise.resolve();
        await Promise.resolve();
        expect(window.fetch).not.toHaveBeenCalled();
        sockets[0].readyState = 1;
        sockets[0].onopen({});
        await lv.handleMessage({ type: 'connect', protocol: PROTOCOL, session_id: 's' });
        await lv.handleMessage({ type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1 });
        expect(events(sent)).toHaveLength(1);
        await lv.handleMessage({ type: 'render', ref: events(sent)[0].ref, effects: [] });
        await save;
        expect(window.fetch).not.toHaveBeenCalled();
        ctx.dom.window.close();
    });

    it('falls back to HTTP once when a connecting socket fails', async () => {
        const ctx = page({ connecting: true });
        const { window, sent, sockets } = ctx;
        window.fetch = okFetch();
        const save = window.djust.handleEvent('save', {});
        await Promise.resolve();
        expect(window.fetch).not.toHaveBeenCalled();
        sockets[0].readyState = 3;
        sockets[0].onclose({ code: 1006 });
        await save;
        expect(window.fetch).toHaveBeenCalledTimes(1);
        expect(events(sent)).toHaveLength(0);
        ctx.dom.window.close();
    });

    async function mounted() {
        const ctx = page();
        const lv = ctx.window.djust.liveViewInstance;
        ctx.window.fetch = okFetch();
        await lv.handleMessage({ type: 'connect', protocol: PROTOCOL, session_id: 's' });
        return { ...ctx, lv };
    }

    it('falls back to HTTP once when the mount answers with an error', async () => {
        const { dom, window, sent, lv } = await mounted();
        const save = window.djust.handleEvent('save', {});
        await Promise.resolve();
        expect(window.fetch).not.toHaveBeenCalled();
        await lv.handleMessage({ type: 'error', error: 'View not found' });
        await save;
        expect(window.fetch).toHaveBeenCalledTimes(1);
        expect(events(sent)).toHaveLength(0);
        dom.window.close();
    });

    it('stops waiting for a mount that never answers, and never sends the action twice', async () => {
        const { dom, window, sent, lv } = await mounted();
        const holds = [];
        const realSetTimeout = window.setTimeout;
        window.setTimeout = (fn, ms, ...rest) => {
            if (ms === 10000) { holds.push(fn); return 0; }
            return realSetTimeout(fn, ms, ...rest);
        };
        const save = window.djust.handleEvent('save', {});
        await Promise.resolve();
        await Promise.resolve();
        expect(window.fetch).not.toHaveBeenCalled();
        expect(holds).toHaveLength(1);
        holds[0]();
        await save;
        expect(window.fetch).toHaveBeenCalledTimes(1);
        // The late mount must not deliver the action a second time.
        await lv.handleMessage({ type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1 });
        await Promise.resolve();
        expect(events(sent)).toHaveLength(0);
        expect(window.fetch).toHaveBeenCalledTimes(1);
        dom.window.close();
    });

    it('shows loading state while an action is held', async () => {
        const ctx = page({ body: '<div dj-view="test.V" dj-root><button id="btn" dj-click="save" dj-loading.disable>go</button></div>' });
        const { window, sent } = ctx;
        const lv = window.djust.liveViewInstance;
        window.fetch = okFetch();
        await lv.handleMessage({ type: 'connect', protocol: PROTOCOL, session_id: 's' });
        const btn = window.document.getElementById('btn');
        const save = window.djust.handleEvent('save', { _targetElement: btn });
        await Promise.resolve();
        expect(btn.disabled).toBe(true);
        expect(btn.classList.contains('djust-loading')).toBe(true);
        lv.disconnect();
        await save;
        expect(btn.disabled).toBe(false);
        expect(btn.classList.contains('djust-loading')).toBe(false);
        expect(events(sent)).toHaveLength(0);
        expect(window.fetch).not.toHaveBeenCalled();
        ctx.dom.window.close();
    });
});

it('advertises the current protocol before accept on automatic connections (#4426)', () => {
    const { dom, sockets } = page();
    expect(new URL(sockets[0].url).searchParams.get('protocol')).toBe(String(PROTOCOL));
    dom.window.close();
});
