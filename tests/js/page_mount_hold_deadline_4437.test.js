/**
 * #4437: a held page action has ONE PAGE_MOUNT_HOLD_MS limit, set when it is
 * first held, across every handover of the page-mount hold.
 *
 * A WebSocket that fails over to SSE, and an SSE stream refused before its
 * ack and retried with a fresh session id, each start a new hold (#4434).
 * Before the fix each hold armed its own 10 s bound, so a chain of failures
 * by close kept the action waiting up to ~30 s before it went over HTTP.
 *
 * The test drives the client's timers and `Date.now()` on a fake clock: every
 * timer the client arms after init is queued and fires only when `advance()`
 * passes its due time, so "within one limit" is a measured fact, not a
 * timing race.
 */

import { describe, it, expect, vi } from 'vitest';
import { JSDOM, VirtualConsole } from 'jsdom';
import fs from 'fs';
import { PROTOCOL } from './_helpers.js';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

const BODY = '<div dj-view="test.V" dj-root>'
    + '<button id="btn" dj-click="save" dj-loading.disable>go</button></div>';

async function page() {
    const dom = new JSDOM(
        `<!DOCTYPE html><html><head></head><body>${BODY}</body></html>`,
        { runScripts: 'dangerously', url: 'http://localhost/items/', pretendToBeVisual: true,
            virtualConsole: new VirtualConsole() },
    );
    const { window } = dom;
    const sockets = [];
    class MockWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor(url) {
            this.url = url;
            this.readyState = MockWebSocket.CONNECTING;
            sockets.push(this);
        }
        send() {}
        close() { this.readyState = MockWebSocket.CLOSED; }
    }
    window.WebSocket = MockWebSocket;
    const streams = [];
    class EventSourceStub {
        constructor(url) {
            this.url = url;
            this.readyState = 0;
            streams.push(this);
        }
        close() { this.readyState = 2; }
    }
    EventSourceStub.CONNECTING = 0;
    EventSourceStub.OPEN = 1;
    EventSourceStub.CLOSED = 2;
    window.EventSource = EventSourceStub;
    window.console = { log() {}, warn() {}, debug() {}, info() {}, error() {} };

    const posts = [];
    window.fetch = vi.fn(async (url, init) => {
        posts.push({ url: String(url), body: init && init.body ? JSON.parse(init.body) : null });
        return {
            ok: true, status: 200, headers: { get: () => null },
            clone() { return this; },
            json: async () => ({ type: 'render', effects: [] }),
        };
    });
    window.eval(clientCode);
    for (let i = 0; i < 50 && !window.djustInitialized; i++) await new Promise(r => setTimeout(r, 0));
    expect(window.djustInitialized).toBe(true);

    // From here on, timers with a delay run on a fake clock.
    const realSetTimeout = window.setTimeout.bind(window);
    const realClearTimeout = window.clearTimeout.bind(window);
    let now = window.Date.now();
    window.Date.now = () => now;
    let nextId = 1e6;
    const queued = new Map();
    window.setTimeout = (fn, ms = 0, ...rest) => {
        if (!(ms > 0)) return realSetTimeout(fn, 0, ...rest);
        const id = ++nextId;
        queued.set(id, { due: now + ms, fn: () => fn(...rest) });
        return id;
    };
    window.clearTimeout = (id) => (queued.has(id) ? queued.delete(id) : realClearTimeout(id));
    const flush = async () => {
        for (let i = 0; i < 5; i++) await new Promise(r => realSetTimeout(r, 0));
    };
    const advance = async (ms) => {
        const until = now + ms;
        for (;;) {
            const due = [...queued].filter(([, t]) => t.due <= until).sort((a, b) => a[1].due - b[1].due);
            if (!due.length) break;
            const [id, t] = due[0];
            queued.delete(id);
            now = t.due;
            t.fn();
            await flush();
        }
        now = until;
        await flush();
    };
    const httpPosts = () => posts.filter(p => !p.url.includes('/message/'));
    const ssePosts = () => posts.filter(p => p.url.includes('/message/') && p.body && p.body.type === 'event');
    return { dom, window, sockets, streams, httpPosts, ssePosts, advance, flush, MockWebSocket };
}

describe('#4437 page-mount hold: one limit per action across handovers', () => {
    it('WebSocket fails, SSE is refused, the retry hangs: the action goes over HTTP once at one limit', async () => {
        const ctx = await page();
        const { window, sockets, streams } = ctx;
        try {
            const ws = window.djust.liveViewInstance;
            expect(ws.transportName).not.toBe('sse');
            // t=0: the action is held by the WebSocket's page mount (#4425).
            const action = window.djust.handleEvent('save', { n: 1 });
            await ctx.flush();
            await ctx.advance(4000);
            expect(ctx.httpPosts()).toHaveLength(0);

            // t=4 s: the socket fails over to SSE, which starts its own hold.
            ws.reconnectAttempts = ws.maxReconnectAttempts;
            sockets[0].readyState = ctx.MockWebSocket.CLOSED;
            sockets[0].onclose({ code: 1006 });
            await ctx.flush();
            expect(window.djust.liveViewInstance.transportName).toBe('sse');
            expect(streams).toHaveLength(1);
            await ctx.advance(4000);
            expect(ctx.httpPosts()).toHaveLength(0);

            // t=8 s: the stream is refused before its ack; the fresh-id retry
            // starts a third hold.
            streams[0].readyState = 2;
            streams[0].onerror(new Error('409'));
            await ctx.flush();
            expect(streams).toHaveLength(2);
            expect(ctx.httpPosts()).toHaveLength(0);

            // Just before the one limit: still held.
            await ctx.advance(1999);
            expect(ctx.httpPosts()).toHaveLength(0);
            // t=10 s: the action's own limit, not the retry's (t=18 s).
            await ctx.advance(1);
            expect(ctx.httpPosts()).toHaveLength(1);
            await action;
            expect(ctx.httpPosts()[0].body).toMatchObject({ n: 1 });

            // The retried stream's own bound, and a late mount, send nothing again.
            await ctx.advance(20000);
            streams[1].readyState = 1;
            streams[1].onopen();
            streams[1].onmessage({ data: JSON.stringify({ type: 'sse_connect', protocol: PROTOCOL, session_id: 's' }) });
            streams[1].onmessage({ data: JSON.stringify({ type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1 }) });
            await window.djust.liveViewInstance._inflight;
            await ctx.flush();
            expect(ctx.httpPosts()).toHaveLength(1);
            expect(ctx.ssePosts()).toHaveLength(0);
        } finally { ctx.dom.window.close(); }
    });

    it('the button leaves its loading state when the limit sends the action', async () => {
        const ctx = await page();
        const { window, sockets } = ctx;
        try {
            const btn = window.document.getElementById('btn');
            const ws = window.djust.liveViewInstance;
            const action = window.djust.handleEvent('save', { _targetElement: btn });
            await ctx.flush();
            expect(btn.disabled).toBe(true);
            await ctx.advance(6000);
            ws.reconnectAttempts = ws.maxReconnectAttempts;
            sockets[0].readyState = ctx.MockWebSocket.CLOSED;
            sockets[0].onclose({ code: 1006 });
            await ctx.flush();
            await ctx.advance(4000);
            expect(ctx.httpPosts()).toHaveLength(1);
            await action;
            await ctx.flush();
            expect(btn.disabled).toBe(false);
            expect(btn.classList.contains('djust-loading')).toBe(false);
        } finally { ctx.dom.window.close(); }
    });
});
