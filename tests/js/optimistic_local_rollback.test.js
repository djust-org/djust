/**
 * Optimistic writes to browser-local state (55-local-bindings.js): a guess
 * lasts until its event is answered, then shows the server's declaration, or
 * goes back to the value before it when the event fails or gets no answer.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'node:fs';

const client = readFileSync('./python/djust/static/djust/client.js', 'utf-8');
const VIEW = 'test.View';
const tick = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));
const optimistic = { optimistic: true };
let dom;

function body(liked = false) {
    return `<section id="post" dj-id="1" data-dj-local='{"liked":${liked},"vote":"none"}'>` +
        `<button id="like" dj-id="2" aria-pressed="${liked}" data-dj-local-bind='{"aria-pressed":"liked"}'></button>` +
        `<p id="up" dj-id="3" hidden data-dj-local-bind='{"hidden":["ne","vote","up"]}'></p></section>`;
}

/** The patch a render sends when the server's `liked` changed. */
const declares = (liked, vote = 'none') => ([
    { type: 'SetAttr', path: [0], d: '1', key: 'data-dj-local', value: JSON.stringify({ liked, vote }) },
    { type: 'SetAttr', path: [0, 0], d: '2', key: 'aria-pressed', value: String(liked) },
]);

async function page({ socket = true, fakeTimers = false } = {}) {
    dom = new JSDOM(`<body><main dj-root dj-view="${VIEW}" dj-id="0">${body()}</main></body>`, {
        url: 'http://localhost/', runScripts: 'dangerously',
    });
    const { window } = dom;
    window.console = { log() {}, debug() {}, info() {}, warn() {}, error() {} };
    window.fetch = vi.fn();
    if (socket) {
        window.eval(`window.WebSocket = class {
            static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
            constructor() { this.readyState = 1; this.sent = []; }
            send(d) { this.sent.push(d); }
            close() { this.readyState = 3; }
        };`);
    } else {
        window.DJUST_USE_WEBSOCKET = false;
    }
    window.eval(client);
    await tick(20);
    const { djust } = window;
    djust.reinitAfterDOMUpdate();
    const ws = djust.liveViewInstance;
    if (socket) {
        await ws.handleMessage({ type: 'mount', view: VIEW, version: 1, html: body(), has_ids: true, protocol: djust.PROTOCOL });
        ws.ws.sent.length = 0;
    }
    const get = (id) => window.document.getElementById(id);
    const rollbacks = [];
    window.document.addEventListener('djust:local-rollback', (event) => rollbacks.push(event.detail));
    if (fakeTimers) {
        // The client reads the timers from its own window.
        vi.useFakeTimers();
        window.setTimeout = setTimeout;
        window.clearTimeout = clearTimeout;
    }
    let version = 1;
    // Until the chain's push is sent; the chain itself ends with the answer.
    const run = async (chain) => {
        const done = chain.exec(get('like'));
        for (let i = 0; i < 20; i += 1) await Promise.resolve();
        return { done };
    };
    return {
        window, djust, ws, get, rollbacks,
        liked: () => get('like').getAttribute('aria-pressed'),
        run,
        like: () => run(djust.js.toggleLocal('liked', optimistic).push('toggle_like')),
        events: () => ws.ws.sent.map((raw) => JSON.parse(raw)).filter((frame) => frame.type === 'event'),
        reply: (ref, extra = {}) => ws.handleMessage({
            type: 'render', source: 'event', view: VIEW, ref,
            ...(extra.patches ? { version: ++version } : {}), ...extra,
        }),
    };
}

afterEach(() => { vi.useRealTimers(); dom?.window.close(); });

describe('optimistic local writes over the socket', () => {
    it('shows the guess at once and sends nothing extra to the server', async () => {
        const p = await page();
        await p.like();
        expect(p.liked()).toBe('true');
        expect(p.events()).toHaveLength(1);
        expect(p.events()[0]).toMatchObject({ event: 'toggle_like', params: {} });
    });

    it('a confirming answer never shows the old value', async () => {
        const p = await page();
        await p.like();
        const seen = [];
        new p.window.MutationObserver(() => seen.push(p.liked())).observe(p.get('like'), { attributes: true });
        await p.reply(p.events()[0].ref, { patches: declares(true) });
        await tick();
        expect(p.liked()).toBe('true');
        expect(seen).not.toContain('false');
        expect(p.rollbacks).toEqual([]);
    });

    it('an answer that leaves the declaration alone puts the server value back', async () => {
        const p = await page();
        await p.like();
        await p.reply(p.events()[0].ref);
        expect(p.liked()).toBe('false');
        // The server answered: its handler reports a refusal, not the client.
        expect(p.rollbacks).toEqual([]);
    });

    it.each([
        ['an error', (p, ref) => p.ws.handleMessage({ type: 'error', error: 'Boom', ref }), 'error'],
        ['a rate limit', (p, ref) => p.ws.handleMessage({ type: 'rate_limit_exceeded', message: 'slow down', ref }), 'rate_limited'],
        ['a refusal', (p, ref) => p.reply(ref, { source: 'refusal' }), 'error'],
        ['a dropped connection', (p) => p.ws.ws.onclose({ code: 1006 }), 'disconnected'],
    ])('%s undoes the guess and says so', async (_name, fail, reason) => {
        const p = await page();
        await p.like();
        await fail(p, p.events()[0].ref);
        await tick();
        expect(p.liked()).toBe('false');
        expect(p.rollbacks).toEqual([{ key: 'liked', reason }]);
    });

    it('a failure of another event leaves the guess alone', async () => {
        const p = await page();
        await p.like();
        p.djust.handleEvent('other', {});
        await p.ws.handleMessage({ type: 'error', error: 'Boom', ref: p.events()[1].ref });
        expect(p.liked()).toBe('true');
    });

    it('no answer: undone at the time limit, and a late answer still counts', async () => {
        const p = await page({ fakeTimers: true });
        await p.like();
        await vi.advanceTimersByTimeAsync(9999);
        expect(p.liked()).toBe('true');
        await vi.advanceTimersByTimeAsync(1);
        expect(p.liked()).toBe('false');
        expect(p.rollbacks).toEqual([{ key: 'liked', reason: 'timeout' }]);
        const answered = p.reply(p.events()[0].ref, { patches: declares(true) });
        await vi.advanceTimersByTimeAsync(100);
        await answered;
        expect(p.liked()).toBe('true');
        expect(p.rollbacks).toHaveLength(1);
    });

    it('two quick clicks: the first answer does not disturb the second guess', async () => {
        const p = await page();
        await p.like();
        await p.like();
        expect(p.liked()).toBe('false');
        const [first, second] = p.events();
        await p.reply(first.ref, { patches: declares(true) });
        expect(p.liked()).toBe('false');
        await p.ws.handleMessage({ type: 'error', error: 'Boom', ref: second.ref });
        // The second click failed, so the first one's result stands.
        expect(p.liked()).toBe('true');
    });

    it('two quick clicks: the first one failing keeps the second guess', async () => {
        const p = await page();
        await p.run(p.djust.js.setLocal('vote', 'down', optimistic).push('vote'));
        await p.run(p.djust.js.setLocal('vote', 'up', optimistic).push('vote'));
        const [first, second] = p.events();
        await p.ws.handleMessage({ type: 'error', error: 'Boom', ref: first.ref });
        expect(p.get('up').hidden).toBe(false);
        await p.reply(second.ref, { patches: declares(false, 'up') });
        expect(p.get('up').hidden).toBe(false);
    });

    it('background work: the guess holds until the batch ends', async () => {
        const p = await page();
        await p.like();
        await p.reply(p.events()[0].ref, { async_pending: true, async_batch: 'b1' });
        expect(p.liked()).toBe('true');
        await p.ws.handleMessage({ type: 'async_complete', async_batch: 'b1' });
        expect(p.liked()).toBe('false');
    });

    it('background work lost with its connection is undone', async () => {
        const p = await page();
        await p.like();
        await p.reply(p.events()[0].ref, { async_pending: true, async_batch: 'b1' });
        p.ws.ws.onclose({ code: 1006 });
        expect(p.liked()).toBe('false');
        expect(p.rollbacks).toEqual([{ key: 'liked', reason: 'disconnected' }]);
    });

    it('failure returns to an earlier local value, not to the declaration', async () => {
        const p = await page();
        await p.djust.js.setLocal('vote', 'up').exec(p.get('like'));
        await p.run(p.djust.js.setLocal('vote', 'none', optimistic).push('vote'));
        expect(p.get('up').hidden).toBe(true);
        await p.ws.handleMessage({ type: 'error', error: 'Boom', ref: p.events()[0].ref });
        expect(p.get('up').hidden).toBe(false);
    });

    it('an ordinary write after the guess is final', async () => {
        const p = await page();
        await p.like();
        await p.djust.js.setLocal('liked', true).exec(p.get('like'));
        await p.ws.handleMessage({ type: 'error', error: 'Boom', ref: p.events()[0].ref });
        expect(p.liked()).toBe('true');
        expect(p.rollbacks).toEqual([]);
    });

    it('a chain without a push is undone when it ends', async () => {
        const p = await page();
        await p.djust.js.toggleLocal('liked', optimistic).exec(p.get('like'));
        expect(p.liked()).toBe('false');
        expect(p.events()).toEqual([]);
    });

    it('a debounced handler: one send answers the whole burst', async () => {
        const p = await page();
        p.djust.setHandlerConfig({ toggle_like: { debounce: { wait: 0.01 } } });
        await p.like();
        await p.like();
        await p.like();
        expect(p.liked()).toBe('true');
        await tick(40);
        expect(p.events()).toHaveLength(1);
        expect(p.liked()).toBe('true');
        await p.reply(p.events()[0].ref);
        expect(p.liked()).toBe('false');
    });

    it('an answer to a later click ends an older background guess', async () => {
        const p = await page();
        await p.like();
        await p.reply(p.events()[0].ref, { async_pending: true, async_batch: 'b1' });
        await p.like();
        expect(p.liked()).toBe('false');
        await p.reply(p.events()[1].ref);
        expect(p.liked()).toBe('false');
        await p.ws.handleMessage({ type: 'async_complete', async_batch: 'b1' });
        expect(p.liked()).toBe('false');
        expect(p.rollbacks).toEqual([]);
    });

    it('a connection lost while a background answer is applied undoes the guess', async () => {
        const p = await page();
        await p.like();
        const applying = p.reply(p.events()[0].ref, {
            async_pending: true, async_batch: 'b1', patches: [{ type: 'SetAttr', path: [0], d: '1', key: 'title', value: 'x' }],
        });
        for (let i = 0; i < 3; i += 1) await Promise.resolve();
        p.ws.ws.onclose({ code: 1006 });
        await applying;
        expect(p.liked()).toBe('false');
        expect(p.rollbacks).toEqual([{ key: 'liked', reason: 'disconnected' }]);
    });

    it('a throttled handler without a trailing send undoes the dropped click', async () => {
        const p = await page();
        p.djust.setHandlerConfig({ toggle_like: { throttle: { interval: 60, trailing: false } } });
        await p.like();
        await p.reply(p.events()[0].ref, { patches: declares(true) });
        await p.like();
        await tick();
        expect(p.events()).toHaveLength(1);
        expect(p.liked()).toBe('true');
        expect(p.rollbacks).toEqual([{ key: 'liked', reason: 'cancelled' }]);
    });

    it('a debounced click replaced by one in another scope is undone at once', async () => {
        const p = await page();
        p.djust.setHandlerConfig({ toggle_like: { debounce: { wait: 0.01 } } });
        const other = p.get('post').cloneNode(true);
        p.get('post').after(other);
        p.djust.reinitAfterDOMUpdate();
        const chain = p.djust.js.toggleLocal('liked', optimistic).push('toggle_like');
        chain.exec(p.get('like'));
        await tick();
        chain.exec(other.querySelector('button'));
        await tick();
        expect(p.liked()).toBe('false');
        expect(other.querySelector('button').getAttribute('aria-pressed')).toBe('true');
        await tick(40);
        expect(p.events()).toHaveLength(1);
        expect(other.querySelector('button').getAttribute('aria-pressed')).toBe('true');
    });

    it('a page mount that cancels a held event undoes its guess', async () => {
        const p = await page();
        p.djust.setHandlerConfig({ toggle_like: { debounce: { wait: 60 } } });
        await p.like();
        await p.ws.handleMessage({ type: 'mount', view: VIEW, version: 1, html: body(), has_ids: true, protocol: p.djust.PROTOCOL });
        await tick();
        expect(p.liked()).toBe('false');
    });

    it('a cached answer settles the guess to its declaration', async () => {
        const p = await page();
        p.djust.setCacheConfig({ toggle_like: { ttl: 60 } });
        await p.like();
        const { ref, params } = p.events()[0];
        await p.reply(ref, { patches: declares(true), cache_request_id: params._cacheRequestId });
        await p.djust.js.setLocal('liked', false).exec(p.get('like'));
        await (await p.like()).done;
        expect(p.events()).toHaveLength(1);
        expect(p.liked()).toBe('true');
        expect(p.rollbacks).toEqual([]);
    });

    it('reserves no payload key', async () => {
        const p = await page();
        p.djust.handleEvent('x', { _guesses: 5 });
        expect(p.events()[0].params).toEqual({ _guesses: 5 });
    });

    it('a scope removed while waiting is ignored', async () => {
        const p = await page();
        await p.like();
        const { ref } = p.events()[0];
        p.get('post').remove();
        await p.ws.handleMessage({ type: 'error', error: 'Boom', ref });
        expect(p.rollbacks).toEqual([]);
    });
});

describe('optimistic local writes over the HTTP fallback', () => {
    const answer = (window, data, init = {}) => ({
        ok: true, status: 200, headers: new window.Headers(), json: async () => data, ...init,
    });

    it('confirms from the answered page', async () => {
        const p = await page({ socket: false });
        p.window.fetch.mockResolvedValue(answer({ Headers }, { type: 'render', html: body(true), version: 1, effects: [] }));
        const { done } = await p.like();
        expect(p.liked()).toBe('true');
        await done;
        expect(p.liked()).toBe('true');
        expect(p.rollbacks).toEqual([]);
        expect(JSON.parse(p.window.fetch.mock.calls[0][1].body)).toEqual({});
    });

    it('puts the server value back when the answer declares it', async () => {
        const p = await page({ socket: false });
        p.window.fetch.mockResolvedValue(answer({ Headers }, { type: 'render', html: body(false), version: 1, effects: [] }));
        await (await p.like()).done;
        expect(p.liked()).toBe('false');
    });

    it.each([
        ['a network failure', (f) => f.mockRejectedValue(new TypeError('Failed to fetch')), 'disconnected'],
        ['a server error', (f) => f.mockResolvedValue(answer({ Headers }, { error: 'Boom' }, { ok: false, status: 500 })), 'error'],
    ])('%s undoes the guess', async (_name, arrange, reason) => {
        const p = await page({ socket: false });
        arrange(p.window.fetch);
        await (await p.like()).done;
        expect(p.liked()).toBe('false');
        expect(p.rollbacks).toEqual([{ key: 'liked', reason }]);
    });
});
