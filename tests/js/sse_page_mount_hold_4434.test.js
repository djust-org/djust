/**
 * #4434: the SSE transport holds page actions until its page mount, as the
 * WebSocket does since #4425.
 *
 * Before the fix `LiveViewSSE.sendEvent` returned false until the `mount`
 * event arrived, so a submit or `dj-change` in that window went to the HTTP
 * fallback and raced the SSE mount, whose older HTML then replaced the page.
 *
 * Contract, run twice: on a page served over SSE directly
 * (`use_websocket: False`) and after a WebSocket fails over to SSE.
 *   - from stream start until the page mount, a page action is held and
 *     shows its loading state;
 *   - the mount sends it once over the SSE message POST, never over HTTP;
 *   - a stream failure before the mount, a mount error or the
 *     PAGE_MOUNT_HOLD_MS limit sends it over HTTP once;
 *   - navigation and an auth refusal cancel it;
 *   - no action is ever sent twice.
 */

import { describe, it, expect, vi } from 'vitest';
import { JSDOM, VirtualConsole } from 'jsdom';
import fs from 'fs';
import { PROTOCOL } from './_helpers.js';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

const BODY = '<div dj-view="test.V" dj-root>'
    + '<button id="btn" dj-click="save" dj-loading.disable>go</button></div>';

/**
 * A page whose live transport is SSE. `failover`: the page starts on a
 * WebSocket that exhausts its reconnects, so 14-init.js switches to SSE.
 */
async function page({ failover = false, holds = null } = {}) {
    const virtualConsole = new VirtualConsole();
    const dom = new JSDOM(
        `<!DOCTYPE html><html><head></head><body>${BODY}</body></html>`,
        { runScripts: 'dangerously', url: 'http://localhost/items/', pretendToBeVisual: true, virtualConsole },
    );
    const { window } = dom;
    const sockets = [];
    const socketSent = [];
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
        send(message) { socketSent.push(JSON.parse(message)); }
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
    if (!failover) window.DJUST_USE_WEBSOCKET = false;
    window.console = { log() {}, warn() {}, debug() {}, info() {}, error() {} };
    if (holds) {
        // Capture every PAGE_MOUNT_HOLD_MS timer, from the first one armed.
        const realSetTimeout = window.setTimeout.bind(window);
        window.setTimeout = (fn, ms, ...rest) => {
            // Only the hold's own bound; the chunk loader also waits 10 s.
            if (ms === 10000 && String(fn).includes('_finishPageMount')) { holds.push(fn); return 900000 + holds.length; }
            return realSetTimeout(fn, ms, ...rest);
        };
    }

    // Every POST: the SSE message endpoint, or the HTTP fallback (the page URL).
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
    // The bundle runs while the document is still loading; its init waits for
    // jsdom's own DOMContentLoaded (a second, manual one would init twice).
    for (let i = 0; i < 50 && !window.djustInitialized; i++) await new Promise(r => setTimeout(r, 0));
    expect(window.djustInitialized).toBe(true);

    let earlyAction = null;
    if (failover) {
        const ws = window.djust.liveViewInstance;
        expect(ws.transportName).not.toBe('sse');
        // An action taken while the first socket connects is held by the
        // WebSocket's own hold (#4425).
        // (Another handler, so its loading state is not the button's.)
        earlyAction = window.djust.handleEvent('note', { n: 'early' });
        ws.reconnectAttempts = ws.maxReconnectAttempts;
        sockets[0].readyState = MockWebSocket.CLOSED;
        sockets[0].onclose({ code: 1006 });
        // The user's next action is a later task: let the held action move
        // to the SSE hold first, as it does in a browser (#4437).
        for (let i = 0; i < 5; i++) await new Promise(r => setTimeout(r, 0));
    }
    const sse = window.djust.liveViewInstance;
    expect(sse.transportName).toBe('sse');
    expect(streams).toHaveLength(1);

    const ssePosts = (type) => posts.filter(p => p.url.includes('/message/') && p.body && p.body.type === type);
    const httpPosts = () => posts.filter(p => !p.url.includes('/message/'));
    const deliver = (stream, frame) => stream.onmessage({ data: JSON.stringify(frame) });
    const open = (stream) => {
        stream.readyState = 1;
        stream.onopen();
        deliver(stream, { type: 'sse_connect', protocol: PROTOCOL, session_id: 's' });
    };
    return { dom, window, sse, streams, posts, ssePosts, httpPosts, socketSent, deliver, open, earlyAction };
}

const flush = async (window) => {
    for (let i = 0; i < 5; i++) await new Promise(r => window.setTimeout(r, 0));
};

/** The page mount, applied: every inbound SSE frame runs on a promise chain. */
async function mount(ctx, stream, extra = {}) {
    ctx.deliver(stream, { type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1, ...extra });
    await ctx.sse._inflight;
    await flush(ctx.window);
}

/** Answer every event the SSE POSTs, so each held action's promise settles. */
async function answerEvents(ctx, stream) {
    for (const post of ctx.ssePosts('event')) {
        ctx.deliver(stream, { type: 'render', ref: post.body.ref, effects: [] });
    }
    await ctx.sse._inflight;
}

for (const failover of [false, true]) {
    const how = failover ? 'after a WebSocket fails over to SSE' : 'on a page served over SSE';

    describe(`page actions before the SSE page mount (#4434), ${how}`, () => {
        it('holds an action until the mount, then sends it once over the SSE POST and never over HTTP', async () => {
            const ctx = await page({ failover });
            const [stream] = ctx.streams;
            const save = ctx.window.djust.handleEvent('save', { n: '4' });
            await flush(ctx.window);
            expect(ctx.httpPosts()).toHaveLength(0);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            ctx.open(stream);
            await flush(ctx.window);
            // The stream is open and acked, but the page is not mounted yet.
            expect(ctx.ssePosts('event')).toHaveLength(0);
            await mount(ctx, stream);
            const events = ctx.ssePosts('event');
            expect(events.map(e => e.body.params.n)).toEqual(failover ? ['early', '4'] : ['4']);
            await answerEvents(ctx, stream);
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            expect(ctx.httpPosts()).toHaveLength(0);
            expect(ctx.socketSent.filter(f => f.type === 'event')).toHaveLength(0);
            // A later mount (a reconnect) does not send them again.
            await mount(ctx, stream);
            expect(ctx.ssePosts('event')).toHaveLength(events.length);
            ctx.dom.window.close();
        });

        it('shows loading state while an action is held', async () => {
            const ctx = await page({ failover });
            const [stream] = ctx.streams;
            const btn = ctx.window.document.getElementById('btn');
            const save = ctx.window.djust.handleEvent('save', { _targetElement: btn });
            await flush(ctx.window);
            expect(btn.disabled).toBe(true);
            expect(btn.classList.contains('djust-loading')).toBe(true);
            ctx.open(stream);
            await mount(ctx, stream);
            await answerEvents(ctx, stream);
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            expect(btn.disabled).toBe(false);
            expect(ctx.httpPosts()).toHaveLength(0);
            ctx.dom.window.close();
        });

        it('sends a held action over HTTP once when the stream fails before the mount', async () => {
            const ctx = await page({ failover });
            const [stream] = ctx.streams;
            ctx.open(stream);
            const save = ctx.window.djust.handleEvent('save', {});
            await flush(ctx.window);
            expect(ctx.httpPosts()).toHaveLength(0);
            // The acked stream drops; EventSource reconnects by itself.
            stream.readyState = 0;
            stream.onerror(new Error('network'));
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            expect(ctx.httpPosts()).toHaveLength(failover ? 2 : 1);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            // The reconnected stream's mount does not send it a second time.
            await mount(ctx, stream);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            expect(ctx.httpPosts()).toHaveLength(failover ? 2 : 1);
            ctx.dom.window.close();
        });

        it('waits for the retried stream when the first is refused before its ack', async () => {
            const ctx = await page({ failover });
            const save = ctx.window.djust.handleEvent('save', {});
            await flush(ctx.window);
            // #3164: a 409 before the ack retries once with a fresh id.
            ctx.streams[0].readyState = 2;
            ctx.streams[0].onerror(new Error('409'));
            expect(ctx.streams).toHaveLength(2);
            await flush(ctx.window);
            expect(ctx.httpPosts()).toHaveLength(0);
            ctx.open(ctx.streams[1]);
            await mount(ctx, ctx.streams[1]);
            expect(ctx.ssePosts('event')).toHaveLength(failover ? 2 : 1);
            await answerEvents(ctx, ctx.streams[1]);
            await save;
            expect(ctx.httpPosts()).toHaveLength(0);
            ctx.dom.window.close();
        });

        it('sends a held action over HTTP once when the mount answers with an error', async () => {
            const ctx = await page({ failover });
            const [stream] = ctx.streams;
            ctx.open(stream);
            const save = ctx.window.djust.handleEvent('save', {});
            await flush(ctx.window);
            ctx.deliver(stream, { type: 'error', error: 'View not found' });
            await ctx.sse._inflight;
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            expect(ctx.httpPosts()).toHaveLength(failover ? 2 : 1);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            ctx.dom.window.close();
        });

        it('stops waiting at the time limit, and a late mount does not send the action twice', async () => {
            const holds = [];
            const ctx = await page({ failover, holds });
            const [stream] = ctx.streams;
            ctx.open(stream);
            const save = ctx.window.djust.handleEvent('save', {});
            await flush(ctx.window);
            expect(ctx.httpPosts()).toHaveLength(0);
            // One bound per hold: the SSE stream's (and the WebSocket's before it).
            expect(holds).toHaveLength(failover ? 2 : 1);
            holds[holds.length - 1]();
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            expect(ctx.httpPosts()).toHaveLength(failover ? 2 : 1);
            await mount(ctx, stream);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            expect(ctx.httpPosts()).toHaveLength(failover ? 2 : 1);
            ctx.dom.window.close();
        });

        it('cancels a held action when the user navigates away', async () => {
            const ctx = await page({ failover });
            const [stream] = ctx.streams;
            ctx.open(stream);
            const save = ctx.window.djust.handleEvent('save', {});
            await flush(ctx.window);
            // TurboNav (or any intentional close) disconnects the stream.
            ctx.sse.disconnect();
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            expect(ctx.httpPosts()).toHaveLength(0);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            ctx.dom.window.close();
        });

        it('cancels a held action when the stream reconnects for a page the user moved to', async () => {
            const ctx = await page({ failover });
            const [stream] = ctx.streams;
            ctx.open(stream);
            const save = ctx.window.djust.handleEvent('save', {});
            await flush(ctx.window);
            ctx.window.history.pushState({}, '', '/elsewhere/');
            stream.readyState = 0;
            stream.onerror(new Error('network'));
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            await mount(ctx, ctx.streams[1]);
            expect(ctx.httpPosts()).toHaveLength(0);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            ctx.dom.window.close();
        });

        it('cancels a held action when the server refuses access', async () => {
            const ctx = await page({ failover });
            const [stream] = ctx.streams;
            ctx.open(stream);
            const save = ctx.window.djust.handleEvent('save', {});
            await flush(ctx.window);
            // A refused mount: one render frame that navigates to the login
            // page (runtime._send_navigate), then the stream ends.
            ctx.deliver(stream, { type: 'render', source: 'mount',
                effects: [{ kind: 'navigate', to: '/login/?next=/items/' }] });
            await ctx.sse._inflight;
            stream.readyState = 2;
            stream.onerror(new Error('closed'));
            await save;
            if (ctx.earlyAction) await ctx.earlyAction;
            expect(ctx.httpPosts()).toHaveLength(0);
            expect(ctx.ssePosts('event')).toHaveLength(0);
            ctx.dom.window.close();
        });
    });
}

describe('the page-mount hold is one implementation (#4434, #1646)', () => {
    it('both transports use the same methods', async () => {
        const { window, dom } = await page();
        const ws = window.djust.LiveViewWebSocket.prototype;
        const sse = window.djust.LiveViewSSE.prototype;
        for (const name of ['_beginPageMount', 'waitForPageMount', '_finishPageMount']) {
            expect(typeof ws[name]).toBe('function');
            expect(sse[name]).toBe(ws[name]);
        }
        dom.window.close();
    });
});
