/**
 * Tests for the client half of ``@debounce`` / ``@throttle``
 * (src/05-handler-rate-limit.ts, wired into ``handleEvent``) — #2656.
 *
 * Before this module the two decorators stamped metadata nothing read:
 * ``debounceTimers`` / ``throttleState`` were declared in 04-cache.ts and
 * only ever CLEARED, and ``window.handlerMetadata`` had zero readers.
 *
 * CLOCK DISCIPLINE (canon #1830). Every timing here runs on a fake clock
 * installed on the JSDOM window and advanced EXPLICITLY by the test. No
 * assertion depends on a real timer winning a race, and none asserts a
 * wall-clock duration — the invariants are ORDERINGS ("nothing has been
 * sent before the window elapses; exactly one thing has been sent after").
 */

import { describe, it, expect } from 'vitest';
import { PROTOCOL } from './_helpers.js';
import { JSDOM } from 'jsdom';
import { openContracts } from './_open_contracts.js';
import fs from 'fs';
import { readClientSource } from '../../scripts/client-source.mjs';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

/**
 * A fully controllable clock: `Date.now` and `setTimeout`/`clearTimeout`
 * are replaced on the JSDOM window, and timers fire only when the test
 * calls `advance()`.
 */
function installClock(win) {
    let now = 1_000_000;
    let seq = 1;
    const timers = new Map(); // id -> {at, fn}

    win.Date.now = () => now;
    win.setTimeout = (fn, delay) => {
        const id = seq++;
        timers.set(id, { at: now + (Number(delay) || 0), fn });
        return id;
    };
    win.clearTimeout = id => {
        timers.delete(id);
    };

    return {
        advance(ms) {
            const target = now + ms;
            for (;;) {
                let dueId = null;
                let dueAt = Infinity;
                timers.forEach((t, id) => {
                    if (t.at <= target && t.at < dueAt) {
                        dueAt = t.at;
                        dueId = id;
                    }
                });
                if (dueId === null) break;
                const t = timers.get(dueId);
                timers.delete(dueId);
                now = t.at;
                t.fn();
            }
            now = target;
        },
        pending: () => timers.size,
    };
}

/**
 * Build a JSDOM running the real bundle, with a recording transport in
 * place of the WebSocket so every outbound event is observable.
 */
function createHarness(handlerConfig) {
    const dom = new JSDOM(
        '<!DOCTYPE html><html><head></head><body>'
        + '<div dj-view="test.V" dj-root><button id="btn" dj-click="search">go</button></div>'
        + openContracts('<button dj-click="search">', 'test.V', ['search'])
        + '</body></html>',
        { runScripts: 'dangerously', url: 'http://localhost/', pretendToBeVisual: true }
    );
    class MockWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor() {
            this.readyState = MockWebSocket.OPEN;
            this.onopen = null;
            this.onclose = null;
            this.onmessage = null;
            this.onerror = null;
        }
        send() {}
        close() {}
    }
    dom.window.WebSocket = MockWebSocket;
    dom.window.console = {
        log: () => {}, error: () => {}, warn: () => {}, debug: () => {}, info: () => {},
    };
    try {
        dom.window.eval(clientCode);
    } catch (_) { /* ignore missing DOM APIs during init */ }
    try {
        dom.window.document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
    } catch (_) { /* noop */ }

    const { window } = dom;

    // Record what would leave the client. `handleEvent` reaches the socket
    // through the bundle-scoped `liveViewWS`, so the recorder has to sit on
    // the real object — assigning a replacement to
    // `window.djust.liveViewInstance` does NOT work (`liveViewWS` is a
    // binding, not a property read).
    //
    // It goes on the PROTOTYPE, not the instance: the bundle re-creates
    // `liveViewWS` (01-dom-helpers-turbo.ts:115) during init, so an
    // instance-level stub is silently bypassed afterwards. That was the
    // first version of this harness, and it reported "0 events sent" for
    // every deferred dispatch — a false RED that looked exactly like a
    // broken gate.
    const ws = window.djust.liveViewInstance;
    if (!ws) throw new Error('harness: liveViewInstance missing — bundle did not init');
    const proto = Object.getPrototypeOf(ws);
    const sent = [];
    proto.sendEvent = function sendEvent(eventName, params) {
        sent.push({ eventName, params });
        return Promise.resolve(null);
    };
    // The recorder stands for a mounted page: no mount frame will release the
    // actions the client holds until its first mount answers (#4425).
    ws._finishPageMount(true);

    if (handlerConfig) window.djust.setHandlerConfig(handlerConfig);

    // Installed AFTER bundle init so the client's own start-up timers use
    // the real ones; only the rate-limit gate's timers land in this queue.
    const clock = installClock(window);
    const http = [];
    window.fetch = (url, options) => {
        http.push({ url, ...options });
        return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    };
    return { dom, window, sent, clock, http };
}

describe('#2656 — @debounce client gate', () => {
    it('1. collapses a burst of N events into ONE send carrying the LAST payload', async () => {
        const { window, sent, clock } = createHarness({
            search: { debounce: { wait: 0.5, max_wait: null } },
        });
        expect(typeof window.djust.applyHandlerRateLimit).toBe('function');

        for (const q of ['a', 'ab', 'abc', 'abcd', 'abcde']) {
            await window.djust.handleEvent('search', { query: q });
        }
        // ORDERING invariant: nothing has left the client while the window
        // is still open, no matter how many events arrived.
        expect(sent).toHaveLength(0);
        expect(clock.pending()).toBe(1);

        clock.advance(500);

        expect(sent).toHaveLength(1);
        expect(sent[0].eventName).toBe('search');
        expect(sent[0].params.query).toBe('abcde'); // last one wins
    });

    it('2. does not send before the wait elapses, and sends exactly once after', async () => {
        const { window, sent, clock } = createHarness({
            search: { debounce: { wait: 0.3, max_wait: null } },
        });
        await window.djust.handleEvent('search', { query: 'x' });
        clock.advance(299);
        expect(sent).toHaveLength(0);
        clock.advance(1);
        expect(sent).toHaveLength(1);
        clock.advance(5000);
        expect(sent).toHaveLength(1); // no repeat
    });

    it('3. max_wait forces a send while a burst is still arriving', async () => {
        const { window, sent, clock } = createHarness({
            search: { debounce: { wait: 0.5, max_wait: 1.0 } },
        });
        // A caller that never pauses for the full 500 ms wait: without
        // max_wait the send would be postponed forever.
        for (let i = 0; i < 10; i++) {
            await window.djust.handleEvent('search', { query: `q${i}` });
            clock.advance(200);
        }
        // 10 * 200 ms = 2000 ms of continuous typing. max_wait=1.0 s must
        // have forced at least one send; plain debounce would have sent 0.
        expect(sent.length).toBeGreaterThanOrEqual(1);
        // And the forced send carries a payload from the burst, not a stale one.
        expect(sent[0].params.query).toMatch(/^q\d$/);
    });

    it('4. an undecorated handler is untouched — sends immediately', async () => {
        const { window, sent, clock } = createHarness({
            search: { debounce: { wait: 0.5, max_wait: null } },
        });
        await window.djust.handleEvent('other_handler', { v: 1 });
        expect(sent).toHaveLength(1);
        expect(clock.pending()).toBe(0);
    });

    it('5. distinct handlers debounce independently', async () => {
        const { window, sent, clock } = createHarness({
            search: { debounce: { wait: 0.5, max_wait: null } },
            filter: { debounce: { wait: 0.5, max_wait: null } },
        });
        await window.djust.handleEvent('search', { q: 1 });
        await window.djust.handleEvent('filter', { q: 2 });
        await window.djust.handleEvent('search', { q: 3 });
        expect(sent).toHaveLength(0);
        clock.advance(500);
        expect(sent).toHaveLength(2);
        expect(sent.map(s => s.eventName).sort()).toEqual(['filter', 'search']);
        expect(sent.find(s => s.eventName === 'search').params.q).toBe(3);
    });

    it('6. the bypass flag is a third argument, never a params key on the wire', async () => {
        const { window, sent, clock } = createHarness({
            search: { debounce: { wait: 0.2, max_wait: null } },
        });
        await window.djust.handleEvent('search', { query: 'z' });
        clock.advance(200);
        expect(sent).toHaveLength(1);
        // Nothing rate-limit-internal may reach the server payload.
        const keys = Object.keys(sent[0].params);
        expect(keys.some(k => /rate|bypass/i.test(k))).toBe(false);
    });

    it('7. falls back to window.handlerMetadata when no mount frame arrived (HTTP path)', async () => {
        const { window, sent, clock } = createHarness(null);
        window.handlerMetadata = { search: { debounce: { wait: 0.4, max_wait: null } } };
        await window.djust.handleEvent('search', { query: 'a' });
        await window.djust.handleEvent('search', { query: 'b' });
        expect(sent).toHaveLength(0);
        clock.advance(400);
        expect(sent).toHaveLength(1);
        expect(sent[0].params.query).toBe('b');
    });
});

describe('#2656 — @throttle client gate', () => {
    it('8. caps the send rate: 10 events inside one interval produce 2 sends', async () => {
        const { window, sent, clock } = createHarness({
            on_scroll: { throttle: { interval: 1.0, leading: true, trailing: true } },
        });
        // Leading edge sends immediately.
        await window.djust.handleEvent('on_scroll', { y: 0 });
        expect(sent).toHaveLength(1);

        // Nine more inside the same 1 s window collapse to ONE trailing send.
        for (let i = 1; i <= 9; i++) {
            await window.djust.handleEvent('on_scroll', { y: i });
            clock.advance(50);
        }
        // 9 * 50 = 450 ms — still inside the window, trailing not yet due.
        expect(sent).toHaveLength(1);

        clock.advance(1000);
        expect(sent).toHaveLength(2);
        expect(sent[1].params.y).toBe(9); // trailing carries the LAST payload
    });

    it('8b. arms ONE trailing timer per window, not one per in-window event', async () => {
        // The #2700 review's gate-off M10: flipping the scheduling guard at
        // 05-handler-rate-limit.ts `if (state.timeoutId === null || ...)` to
        // `if (true)` survived the whole suite. It is not a semantic no-op —
        // it leaks a timer per in-window event, and once the duplicates drain
        // the `else` branch DELETES the state entry, so the NEXT event reads
        // as a fresh leading edge and sends immediately, breaking the cap.
        //
        // Nothing saw it because two mechanisms shadow each other: the
        // `if (pending)` null-guard in the timer callback absorbs every
        // duplicate, so `sent` looks identical either way. This case asserts
        // on the TIMER COUNT instead, which is the only place the scheduling
        // guard is observable — it is the test that makes that mechanism
        // independently reachable (#2135).
        const { window, sent, clock } = createHarness({
            m: { throttle: { interval: 1.0, leading: true, trailing: true } },
        });
        await window.djust.handleEvent('m', { n: 1 }); // leading edge, sends
        expect(sent).toHaveLength(1);
        expect(clock.pending()).toBe(0);

        for (let i = 2; i <= 6; i++) {
            await window.djust.handleEvent('m', { n: i });
            clock.advance(50);
        }
        expect(clock.pending()).toBe(1); // one trailing timer, not five

        clock.advance(1000);
        expect(sent).toHaveLength(2);
        expect(sent[1].params.n).toBe(6);
        expect(clock.pending()).toBe(0);
    });

    it('9. leading edge fires immediately; trailing carries the last payload', async () => {
        const { window, sent, clock } = createHarness({
            move: { throttle: { interval: 0.5, leading: true, trailing: true } },
        });
        await window.djust.handleEvent('move', { n: 1 });
        expect(sent).toHaveLength(1);
        expect(sent[0].params.n).toBe(1);

        await window.djust.handleEvent('move', { n: 2 });
        await window.djust.handleEvent('move', { n: 3 });
        expect(sent).toHaveLength(1); // still capped

        clock.advance(500);
        expect(sent).toHaveLength(2);
        expect(sent[1].params.n).toBe(3);
    });

    it('10. trailing=False drops everything after the leading edge', async () => {
        const { window, sent, clock } = createHarness({
            on_resize: { throttle: { interval: 1.0, leading: true, trailing: false } },
        });
        await window.djust.handleEvent('on_resize', { w: 1 });
        await window.djust.handleEvent('on_resize', { w: 2 });
        await window.djust.handleEvent('on_resize', { w: 3 });
        expect(sent).toHaveLength(1);
        clock.advance(5000);
        expect(sent).toHaveLength(1); // nothing trailing
        // A new window opens once the interval has passed.
        await window.djust.handleEvent('on_resize', { w: 4 });
        expect(sent).toHaveLength(2);
        expect(sent[1].params.w).toBe(4);
    });

    it('11. leading=False suppresses the immediate send and only sends trailing', async () => {
        const { window, sent, clock } = createHarness({
            tick: { throttle: { interval: 0.4, leading: false, trailing: true } },
        });
        await window.djust.handleEvent('tick', { n: 1 });
        expect(sent).toHaveLength(0); // no leading send
        await window.djust.handleEvent('tick', { n: 2 });
        expect(sent).toHaveLength(0);
        clock.advance(400);
        expect(sent).toHaveLength(1);
        expect(sent[0].params.n).toBe(2);
    });

    it('12. @debounce wins when a handler carries both', async () => {
        const { window, sent, clock } = createHarness({
            both: {
                debounce: { wait: 0.5, max_wait: null },
                throttle: { interval: 0.1, leading: true, trailing: true },
            },
        });
        await window.djust.handleEvent('both', { n: 1 });
        // A throttle leading edge would have sent immediately; debounce does not.
        expect(sent).toHaveLength(0);
        clock.advance(500);
        expect(sent).toHaveLength(1);
    });
});

describe('#2656 — mount-frame transport', () => {
    it('15. a mount frame carrying handler_config installs the gate', async () => {
        // The CSP-strict transport: no inline <script>, config rides the
        // mount frame like `cache_config` does. This drives the REAL socket
        // message handler rather than calling setHandlerConfig directly.
        const { window, sent, clock } = createHarness(null);
        const ws = window.djust.liveViewInstance;
        expect(ws && ws.ws && typeof ws.ws.onmessage).toBe('function');

        ws.ws.onmessage({
            data: JSON.stringify({
                type: 'mount',
                version: 1,
                handler_config: { search: { debounce: { wait: 0.5, max_wait: null } } },
            }),
        });
        // `handleMessage` chains `_handleMessageImpl` onto `_inflight`
        // (#1098), so the frame is processed asynchronously.
        await ws._inflight;

        await window.djust.handleEvent('search', { query: 'a' });
        await window.djust.handleEvent('search', { query: 'b' });
        expect(sent).toHaveLength(0); // the mount frame's config took effect
        clock.advance(500);
        expect(sent).toHaveLength(1);
        expect(sent[0].params.query).toBe('b');
    });
});

describe('#2656 — flush and teardown', () => {
    it('13. flushHandlerRateLimit sends the pending debounced payload at once', async () => {
        const { window, sent, clock } = createHarness({
            search: { debounce: { wait: 5.0, max_wait: null } },
        });
        // Several keystrokes then submit: the flush must carry the LAST one,
        // the same last-payload-wins rule the timer path obeys.
        await window.djust.handleEvent('search', { query: 'ty' });
        await window.djust.handleEvent('search', { query: 'typed' });
        await window.djust.handleEvent('search', { query: 'typed-then-submitted' });
        expect(sent).toHaveLength(0);

        window.djust.flushHandlerRateLimit();

        expect(sent).toHaveLength(1);
        expect(sent[0].params.query).toBe('typed-then-submitted');
        // The cancelled timer must not fire a second copy later.
        clock.advance(10_000);
        expect(sent).toHaveLength(1);
    });

    it('14. flush drains a pending throttle trailing payload too', async () => {
        const { window, sent, clock } = createHarness({
            move: { throttle: { interval: 2.0, leading: true, trailing: true } },
        });
        await window.djust.handleEvent('move', { n: 1 }); // leading
        await window.djust.handleEvent('move', { n: 2 }); // parked as trailing
        expect(sent).toHaveLength(1);

        window.djust.flushHandlerRateLimit();

        expect(sent).toHaveLength(2);
        expect(sent[1].params.n).toBe(2);
        clock.advance(10_000);
        expect(sent).toHaveLength(2);
    });
});


describe('#2705 — pending edits survive teardown without crossing mounts', () => {
    it.each(['pagehide', 'close'])('flushes handler debounce exactly once on %s', async (cause) => {
        const { window, sent, clock, http } = createHarness({search: {debounce: {wait: 5}}});
        window.document.cookie = 'csrftoken=token2705';
        await window.djust.handleEvent('search', {query: 'last-edit'});
        if (cause === 'pagehide') window.dispatchEvent(new window.Event('pagehide'));
        window.djust.liveViewInstance.ws.onclose({code: 1006});
        clock.advance(10_000);
        expect(sent).toHaveLength(0);
        expect(http).toHaveLength(1);
        expect(http[0].keepalive).toBe(true);
        expect(http[0].headers['X-CSRFToken']).toBe('token2705');
        expect(JSON.parse(http[0].body)).toEqual({query: 'last-edit'});
    });

    it('flushes an element debounce even when its handler is also debounced', () => {
        const { window, clock, http, sent } = createHarness({search: {debounce: {wait: 5}}});
        const button = window.document.querySelector('#btn');
        button.setAttribute('dj-debounce', '5000');
        button.click();
        expect(http).toHaveLength(0);
        window.dispatchEvent(new window.Event('pagehide'));
        clock.advance(10_000);
        expect(sent).toHaveLength(0);
        expect(http).toHaveLength(1);
        expect(http[0].headers['X-Djust-Event']).toBe('search');
    });

    it('flushes a pending handler throttle tail without duplicating its leading send', async () => {
        const { window, clock, http, sent } = createHarness({search: {
            throttle: {interval: 5, leading: true, trailing: true},
        }});
        await window.djust.handleEvent('search', {query: 'leading'});
        await window.djust.handleEvent('search', {query: 'trailing'});
        window.dispatchEvent(new window.Event('pagehide'));
        clock.advance(10_000);
        expect(sent).toHaveLength(1);
        expect(http).toHaveLength(1);
        expect(JSON.parse(http[0].body)).toEqual({query: 'trailing'});
    });

    it('a second mount cancels old timers and replaces all event configuration', async () => {
        const { window, clock, sent, http } = createHarness(null);
        const ws = window.djust.liveViewInstance;
        const mount = async data => {
            ws.ws.onmessage({data: JSON.stringify({type: 'mount', version: 1, ...data})});
            await ws._inflight;
        };
        window.handlerMetadata = {search: {debounce: {wait: 5}}};
        await mount({handler_config: window.handlerMetadata,
            cache_config: {search: {ttl: 60}},
            optimistic_rules: {search: {action: 'hide', selector: '#btn'}}});
        await window.djust.handleEvent('search', {query: 'old-view'});
        await mount({});
        expect(window.djust._optimisticRules).toEqual({});
        await window.djust.handleEvent('search', {query: 'new-view'});
        // BEFORE the clock moves: the second mount carried no handler_config,
        // so `search` must dispatch IMMEDIATELY. Asserting only after
        // `advance` cannot tell "sent now" from "debounced, then sent" — which
        // is what let the `handlerMountConfigured` guard survive gate-off.
        // `window.handlerMetadata` still holds the OLD view's debounce
        // (mixins/template.py Object.assign-es into it across navigations),
        // so without the guard this is 0 here.
        expect(sent).toHaveLength(1);
        clock.advance(10_000);
        expect(sent).toHaveLength(1);
        expect(sent[0].params).toEqual({query: 'new-view'});
        expect(http).toHaveLength(0);
        expect(window.document.querySelector('#btn').style.display).not.toBe('none');
    });
});


describe('#2705 — element and SSE lifecycle parity', () => {
    it('flushes blur-deferred input and cancels a leading-only element throttle on remount', async () => {
        const {window, clock, sent, http} = createHarness(null);
        const root = window.document.querySelector('[dj-root]');
        root.insertAdjacentHTML('beforeend', '<input id="edit" dj-input="search" dj-debounce="blur">');
        const input = window.document.querySelector('#edit');
        input.value = 'last-blur-edit';
        input.dispatchEvent(new window.Event('input', {bubbles: true}));
        window.dispatchEvent(new window.Event('pagehide'));
        input.dispatchEvent(new window.Event('blur'));
        expect(http).toHaveLength(1);
        expect(JSON.parse(http[0].body).value).toBe('last-blur-edit');
        const btn = window.document.querySelector('#btn');
        btn.setAttribute('dj-throttle', '5000');
        btn.click();
        expect(sent).toHaveLength(1);
        const ws = window.djust.liveViewInstance;
        ws.ws.onmessage({data: JSON.stringify({type: 'mount'})});
        await ws._inflight;
        btn.click();
        expect(sent).toHaveLength(2);
        clock.advance(10_000);
        expect(http).toHaveLength(1);
    });

    it('SSE mounts replace the same handler, cache and optimistic config', async () => {
        const {window, sent, clock} = createHarness(null);
        const sse = new window.djust.LiveViewSSE();
        await sse.handleMessage({type: 'mount', handler_config: {search: {debounce: {wait: 5}}},
            cache_config: {search: {ttl: 30}}, optimistic_rules: {search: {action: 'hide'}}});
        await window.djust.handleEvent('search', {query: 'old'});
        await sse.handleMessage({type: 'mount'});
        await window.djust.handleEvent('search', {query: 'new'});
        clock.advance(10_000);
        expect(sent).toHaveLength(1);
        expect(sent[0].params).toEqual({query: 'new'});
        expect(window.djust._optimisticRules).toEqual({});
    });

    it('SSE teardown uses its existing session message endpoint with keepalive', () => {
        const {window, http} = createHarness(null);
        const sse = new window.djust.LiveViewSSE();
        sse.sseBaseUrl = '/djust/sse/session2705/';
        sse.viewMounted = true;
        expect(sse.sendTeardownEvent('search', {query: 'last'}, null)).toBe(true);
        expect(http).toHaveLength(1);
        expect(http[0].url).toBe('/djust/sse/session2705/message/');
        expect(http[0].keepalive).toBe(true);
        expect(http[0].credentials).toBe('include');
        expect(JSON.parse(http[0].body)).toEqual({type: 'event', event: 'search', params: {query: 'last'}});
    });
});


it('#2705 coalesces an old handler-level edit with its newer element-level edit', async () => {
    const {window, clock, sent, http} = createHarness({search: {debounce: {wait: 5}}});
    const root = window.document.querySelector('[dj-root]');
    root.insertAdjacentHTML('beforeend', '<input id="edit" dj-input="search" dj-debounce="500">');
    const input = window.document.querySelector('#edit');
    input.value = 'old';
    input.dispatchEvent(new window.Event('input', {bubbles: true}));
    clock.advance(500); // now pending in the handler gate
    input.value = 'new';
    input.dispatchEvent(new window.Event('input', {bubbles: true}));
    window.dispatchEvent(new window.Event('pagehide'));
    clock.advance(10_000);
    expect(http).toHaveLength(1);
    expect(JSON.parse(http[0].body).value).toBe('new');
    expect(sent).toHaveLength(0);
});


it('#2705 intentional navigation cancels timers before the delayed socket close', async () => {
    const {window, clock, sent, http} = createHarness({search: {debounce: {wait: 5}}});
    await window.djust.handleEvent('search', {query: 'old-view'});
    window.djust.liveViewInstance.disconnect();
    clock.advance(10_000);
    expect(sent).toHaveLength(0);
    expect(http).toHaveLength(0);
});

it('#2705 a delayed old socket close cannot cancel a new mount edit', async () => {
    const {window, clock, sent, http} = createHarness(null);
    const ws = window.djust.liveViewInstance;
    const oldClose = ws.ws.onclose;
    ws.disconnect();
    ws.connect();
    ws.ws.onopen({});
    ws.ws.onmessage({data: JSON.stringify({type: 'mount', version: 1,
        handler_config: {search: {debounce: {wait: 0.5}}}})});
    await ws._inflight;
    await window.djust.handleEvent('search', {query: 'new-view'});
    oldClose({});
    clock.advance(500);
    expect(sent).toHaveLength(1);
    expect(sent[0].params).toEqual({query: 'new-view'});
    expect(http).toHaveLength(0);
    expect(ws.viewMounted).toBe(true);
});


describe('#2721 — a sibling mount is not a view-replacement boundary', () => {
    /**
     * `case 'mount'` is the reply to EVERY mount request on the socket, not
     * only the page view's. `13-lazy-hydration.ts` mounts each `dj-lazy`
     * element through `liveViewWS.mount()` on the SAME socket by design
     * (`:146`), and so does `hydrateAll()`. Resetting the whole client config on any of those wiped the
     * PAGE view's `@debounce` / `@throttle` / `@cache` gate and its optimistic
     * rules — silently, with no error and no warning.
     *
     * The shape below is the proof: one page view + one `dj-lazy` sibling,
     * both mounting on one socket, then a three-event burst on the page
     * view's debounced handler. Driven through the real `autoMount` and
     * `lazyHydration.hydrateAll()` paths, not a synthesized mount frame —
     * the routing is what is under test.
     */
    const OPTIMISTIC = {search: {action: 'toggle_class', selector: '#btn', class: 'busy'}};

    function twoViewHarness() {
        const h = createHarness(null);
        const ws = h.window.djust.liveViewInstance;
        h.window.document.body.insertAdjacentHTML(
            'beforeend',
            '<div id="side" dj-view="test.Sidebar" dj-lazy="viewport"></div>'
        );
        h.deliverMount = async data => {
            ws.ws.onmessage({data: JSON.stringify({type: 'mount', version: 1, ...data})});
            await ws._inflight;
        };
        // The PAGE view mounts via the real `connect` -> `autoMount` route,
        // which is what marks `test.V` as the primary view.
        h.mountPage = async () => {
            ws.ws.onmessage({data: JSON.stringify({type: 'connect', protocol: PROTOCOL, session_id: 's2721'})});
            await ws._inflight;
            await h.deliverMount({
                view: 'test.V',
                handler_config: {search: {debounce: {wait: 5}}},
                cache_config: {search: {ttl: 60}},
                optimistic_rules: OPTIMISTIC,
            });
        };
        h.ws = ws;
        return h;
    }

    it('a lazy sibling mount leaves the page view debounce and optimistic rules intact', async () => {
        const {window, sent, clock, http, ws, mountPage, deliverMount} = twoViewHarness();
        await mountPage();
        expect(ws.primaryViewPath).toBe('test.V');

        // The lazy sibling hydrates on the SAME socket.
        window.djust.lazyHydration.hydrateAll();
        await deliverMount({view: 'test.Sidebar',
            handler_config: {sidebar_toggle: {debounce: {wait: 5}}}});

        // ORDERING invariant: the page view's burst is still collapsed.
        for (const q of ['a', 'b', 'c']) {
            await window.djust.handleEvent('search', {query: q});
        }
        expect(sent).toHaveLength(0);   // pre-fix: 3
        clock.advance(10_000);
        expect(sent).toHaveLength(1);
        expect(sent[0].params.query).toBe('c');
        // The page view's `@cache` config survived the sibling mount too —
        // a cacheable send carries a cache request id (pre-fix: absent).
        expect(sent[0].params._cacheRequestId).toBeTruthy();
        expect(http).toHaveLength(0);
        expect(window.djust._optimisticRules).toEqual(OPTIMISTIC);   // pre-fix: {}
    });

    it('the sibling mount ADDS its own handler config without disturbing the page view', async () => {
        const {window, sent, clock, mountPage, deliverMount} = twoViewHarness();
        await mountPage();
        window.djust.lazyHydration.hydrateAll();
        await deliverMount({view: 'test.Sidebar',
            handler_config: {sidebar_toggle: {debounce: {wait: 5}}}});

        // Both views' handlers are gated, each by its own config.
        await window.djust.handleEvent('sidebar_toggle', {open: true});
        await window.djust.handleEvent('search', {query: 'q'});
        expect(sent).toHaveLength(0);
        clock.advance(10_000);
        expect(sent.map(s => s.eventName).sort()).toEqual(['search', 'sidebar_toggle']);
    });

    it('the PAGE view own remount is still a full reset', async () => {
        const {window, sent, clock, mountPage, deliverMount} = twoViewHarness();
        await mountPage();
        window.djust.lazyHydration.hydrateAll();
        await deliverMount({view: 'test.Sidebar',
            handler_config: {sidebar_toggle: {debounce: {wait: 5}}}});

        // A live_redirect / reconnect remount of the page view carries no
        // config: everything the previous page installed must be gone.
        await deliverMount({view: 'test.V'});
        expect(window.djust._optimisticRules).toEqual({});
        await window.djust.handleEvent('search', {query: 'after-remount'});
        await window.djust.handleEvent('sidebar_toggle', {open: false});
        expect(sent).toHaveLength(2);   // neither is debounced any more
        clock.advance(10_000);
        expect(sent).toHaveLength(2);
    });
});


it('#2721 a teardown response is never parsed or applied to the next view', async () => {
    const {window, clock} = createHarness({search: {debounce: {wait: 5}}});
    let jsonReads = 0;
    window.fetch = () => Promise.resolve({
        ok: true,
        json: () => {
            jsonReads += 1;
            return Promise.resolve({
                patches: [{type: 'SetText', path: [], text: 'from the outgoing view'}],
                timing: {pinned: 2721},
            });
        },
    });
    await window.djust.handleEvent('search', {query: 'last-edit'});
    window.dispatchEvent(new window.Event('pagehide'));
    clock.advance(10_000);
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    // `11-event-handler.ts` returns before `response.json()` when a teardown
    // transport is active, so the outgoing view's patches never reach the DOM.
    expect(jsonReads).toBe(0);
    expect(window._lastPatchTiming).toBeUndefined();
});


it('#2721 a teardown flush does not burn the #1674 degraded-mount warning', async () => {
    const {window, clock} = createHarness({search: {debounce: {wait: 5}}});
    const warnings = [];
    window.console.warn = (...args) => warnings.push(args.join(' '));
    await window.djust.handleEvent('search', {query: 'last-edit'});
    window.dispatchEvent(new window.Event('pagehide'));
    clock.advance(10_000);
    await Promise.resolve();
    // The WS branch falls through by design (no `sendTeardownEvent` on
    // `LiveViewWebSocket`), which says nothing about the socket's health.
    expect(warnings.filter(w => /LIVEVIEW_ALLOWED_MODULES/.test(w))).toHaveLength(0);
});


describe('#2705 — live_redirect is the view-replacement boundary', () => {
    /**
     * #2721 keyed the full reset on `data.view === primaryViewPath`, recorded
     * at `autoMount`. A `live_redirect` navigates over the SAME socket by
     * sending `live_redirect_mount` for the NEW view, whose mount reply
     * echoes the NEW path — which cannot equal the path `autoMount`
     * recorded. So the reply took the ADDITIVE branch: view A's handler
     * config, cache rules and optimistic rules governed view B, and a timer
     * armed on A before the navigation fired against B. Driven through the
     * real `navigation` frame -> `handleLiveRedirect` -> `live_redirect_mount`
     * route, not a synthesized primary mount.
     */
    const OPTIMISTIC_A = {search: {action: 'toggle_class', selector: '#btn', class: 'busy'}};

    function redirectHarness() {
        const h = createHarness(null);
        // Resolve the instance AT CALL TIME. The bundle's init sequence
        // re-creates `liveViewWS` / `liveViewInstance` (14-init.ts:110) on a
        // real timer after `createHarness` returns, so an instance captured
        // here goes stale: driving its socket exercises a DIFFERENT object
        // than the one 18-navigation.ts sends through, and a per-instance
        // field like `primaryViewPath` diverges between the two. (The #2721
        // harness above survives this only because it asserts module-global
        // state.)
        const live = () => h.window.djust.liveViewInstance;
        h.window.djust._routeMap = {'/': 'test.V', '/b/': 'test.B'};
        h.frames = [];
        // On the PROTOTYPE, like `sendEvent` in createHarness, so every
        // socket instance records.
        Object.getPrototypeOf(live().ws).send = raw => h.frames.push(JSON.parse(raw));
        h.deliver = async data => {
            live().ws.onmessage({data: JSON.stringify(data)});
            await live()._inflight;
        };
        h.mountA = async () => {
            // `djustInit()` is deferred to a MICROTASK when the document is
            // not 'loading' (14-init.ts #2185) and creates the instance that
            // owns the socket from then on. Settle it BEFORE the connect
            // frame, or the frame lands on the pre-init instance and the
            // mount reply on its replacement, one await later.
            await Promise.resolve();
            await h.deliver({type: 'connect', protocol: PROTOCOL, session_id: 's2705'});
            await h.deliver({type: 'mount', version: 1, view: 'test.V',
                handler_config: {search: {debounce: {wait: 5}}},
                cache_config: {search: {ttl: 60}},
                optimistic_rules: OPTIMISTIC_A});
        };
        h.redirectToB = async () => {
            await h.deliver({type: 'render', effects: [{kind: 'navigation', action: 'live_redirect', path: '/b/'}]});
        };
        h.live = live;
        return h;
    }

    it('the mount reply to live_redirect_mount is a full reset of view A config', async () => {
        const {window, sent, clock, http, live, mountA, redirectToB, deliver, frames} = redirectHarness();
        await mountA();
        expect(live().primaryViewPath).toBe('test.V');

        await redirectToB();
        const outgoing = frames.filter(f => f.type === 'live_redirect_mount');
        expect(outgoing).toHaveLength(1);
        expect(outgoing[0].view).toBe('test.B');

        // The reply echoes the NEW view and carries no config of its own.
        await deliver({type: 'mount', version: 2, view: 'test.B'});
        expect(window.djust._optimisticRules).toEqual({});   // pre-fix: OPTIMISTIC_A

        // View A's `@debounce`/`@cache` must not govern view B: dispatch is
        // immediate (asserted BEFORE the clock moves, #2721 M5) and uncached.
        await window.djust.handleEvent('search', {query: 'view-b'});
        expect(sent).toHaveLength(1);   // pre-fix: 0 (still debounced by A)
        expect(sent[0].params._cacheRequestId).toBeUndefined();
        clock.advance(10_000);
        expect(sent).toHaveLength(1);
        expect(http).toHaveLength(0);
    });

    it('a timer armed on view A before the navigation does not fire against view B', async () => {
        const {window, sent, clock, http, mountA, redirectToB, deliver} = redirectHarness();
        await mountA();
        await window.djust.handleEvent('search', {query: 'armed-on-a'});
        expect(sent).toHaveLength(0);

        await redirectToB();
        await deliver({type: 'mount', version: 2, view: 'test.B'});
        clock.advance(10_000);
        expect(sent).toHaveLength(0);   // pre-fix: 1, {query: 'armed-on-a'} sent to B
        expect(http).toHaveLength(0);
    });

    it('an element-level dj-debounce armed on view A is cancelled by the navigation too', async () => {
        const {window, sent, clock, http, mountA, redirectToB, deliver} = redirectHarness();
        await mountA();
        const button = window.document.querySelector('#btn');
        button.setAttribute('dj-debounce', '5000');
        button.click();
        expect(sent).toHaveLength(0);

        await redirectToB();
        await deliver({type: 'mount', version: 2, view: 'test.B'});
        clock.advance(10_000);
        expect(sent).toHaveLength(0);
        expect(http).toHaveLength(0);
    });

    it('a lazy sibling that mounts AFTER the redirect is still additive', async () => {
        const {window, sent, clock, mountA, redirectToB, deliver} = redirectHarness();
        await mountA();
        await redirectToB();
        await deliver({type: 'mount', version: 2, view: 'test.B',
            handler_config: {search: {debounce: {wait: 5}}}});
        await deliver({type: 'mount', version: 1, view: 'test.Sidebar',
            handler_config: {sidebar_toggle: {debounce: {wait: 5}}}});
        for (const q of ['a', 'b', 'c']) {
            await window.djust.handleEvent('search', {query: q});
        }
        expect(sent).toHaveLength(0);   // B's own debounce survived the sibling
        clock.advance(10_000);
        expect(sent).toHaveLength(1);
        expect(sent[0].params.query).toBe('c');
    });
});


describe('#2705 — back/forward is the same boundary as live_redirect (#1646 twin)', () => {
    it('a popstate remount cancels the timer armed on the view being left and resets its config', async () => {
        const h = createHarness(null);
        const live = () => h.window.djust.liveViewInstance;
        const {window, sent, clock, http} = h;
        window.djust._routeMap = {'/': 'test.V', '/b/': 'test.B'};
        const frames = [];
        Object.getPrototypeOf(live().ws).send = raw => frames.push(JSON.parse(raw));
        const deliver = async data => {
            live().ws.onmessage({data: JSON.stringify(data)});
            await live()._inflight;
        };
        await Promise.resolve();   // settle the deferred djustInit() (see redirectHarness)
        await deliver({type: 'connect', protocol: PROTOCOL, session_id: 's2705b'});
        await deliver({type: 'mount', version: 1, view: 'test.V'});
        // Forward to B, whose handler is debounced; arm a timer there.
        await deliver({type: 'render', effects: [{kind: 'navigation', action: 'live_redirect', path: '/b/'}]});
        await deliver({type: 'mount', version: 2, view: 'test.B',
            handler_config: {search: {debounce: {wait: 5}}},
            optimistic_rules: {search: {action: 'hide', selector: '#btn'}}});
        await window.djust.handleEvent('search', {query: 'armed-on-b'});
        expect(sent).toHaveLength(0);

        // Browser back: the popstate handler resolves '/' and remounts A over
        // the same socket via its OWN `live_redirect_mount` sender.
        window.history.pushState({djust: true, redirect: true}, '', '/');
        window.dispatchEvent(new window.PopStateEvent('popstate', {state: {djust: true, redirect: true}}));
        // The handler is async (awaits guarded SW / snapshot lookups); let it run.
        for (let i = 0; i < 5; i++) await Promise.resolve();
        const back = frames.filter(f => f.type === 'live_redirect_mount');
        expect(back.map(f => f.view)).toEqual(['test.B', 'test.V']);

        await deliver({type: 'mount', version: 3, view: 'test.V'});
        expect(window.djust._optimisticRules).toEqual({});   // B's rules gone
        clock.advance(10_000);
        expect(sent).toHaveLength(0);   // pre-fix: {query: 'armed-on-b'} sent to A
        await window.djust.handleEvent('search', {query: 'back-on-a'});
        expect(sent).toHaveLength(1);   // pre-fix: 0 — still debounced by B's config
        expect(http).toHaveLength(0);
    });

    it('every live_redirect_mount sender in the bundle source routes through liveRedirectMount', () => {
        // Structural pin (#1646): the boundary lives in ONE method. A future
        // sender that calls `sendMessage` with a `live_redirect_mount` frame
        // directly would re-open the gap for that path only.
        const nav = readClientSource('./python/djust/static/djust/src/18-navigation.ts');
        const senders = nav.match(/type: 'live_redirect_mount'/g) || [];
        const routed = nav.match(/liveViewWS\.liveRedirectMount\(outgoing\)/g) || [];
        expect(senders.length).toBe(2);   // handleLiveRedirect + popstate
        expect(routed.length).toBe(senders.length);
        expect(nav).not.toMatch(/liveViewWS\.sendMessage\(outgoing\)/);
    });
});


it('#2705 a timer armed on view A cannot fire in the window between live_redirect_mount and its reply', async () => {
    // The socket is ORDERED: anything sent after `live_redirect_mount` is
    // processed by the server against the NEW view, even though the old DOM
    // is still on screen until the reply lands. So the cancel has to happen
    // at SEND time; the reply's own reset (`installMountEventConfig`) is too
    // late for this window — and, for the cases above, shadows it (#2135).
    const h = createHarness({search: {debounce: {wait: 5}}});
    const live = () => h.window.djust.liveViewInstance;
    const {window, sent, clock, http} = h;
    window.djust._routeMap = {'/': 'test.V', '/b/': 'test.B'};
    const frames = [];
    Object.getPrototypeOf(live().ws).send = raw => frames.push(JSON.parse(raw));
    await Promise.resolve();
    live().ws.onmessage({data: JSON.stringify({type: 'connect', protocol: PROTOCOL, session_id: 's2705w'})});
    await live()._inflight;
    live().ws.onmessage({data: JSON.stringify({type: 'mount', version: 1, view: 'test.V',
        handler_config: {search: {debounce: {wait: 5}}}})});
    await live()._inflight;
    await window.djust.handleEvent('search', {query: 'armed-on-a'});
    expect(sent).toHaveLength(0);

    live().ws.onmessage({data: JSON.stringify({type: 'render', effects: [{kind: 'navigation', action: 'live_redirect', path: '/b/'}]})});
    await live()._inflight;
    expect(frames.filter(f => f.type === 'live_redirect_mount')).toHaveLength(1);
    // No reply yet: the clock runs out INSIDE the window.
    clock.advance(10_000);
    expect(sent).toHaveLength(0);   // pre-fix / reply-only reset: 1, routed to view B
    expect(http).toHaveLength(0);
});

it.each([4401, 4403])('#3265 auth close %i cancels pending edits without HTTP replay', async code => {
    const { dom, window, sent, clock, http } = createHarness({search: {debounce: {wait: 5}}});
    try {
        window.document.cookie = 'csrftoken=token3265';
        await window.djust.handleEvent('search', {query: 'private-edit'});
        const client = window.djust.liveViewInstance;
        const refused = [];
        window.addEventListener('djust:auth-refused', event => refused.push(event.detail.code));
        client.ws.readyState = 3;
        client.ws.onclose({code});
        clock.advance(10_000);
        expect(http).toHaveLength(0);
        expect(sent).toHaveLength(0);
        expect(client.enabled).toBe(false);
        expect(client.reconnectAttempts).toBe(0);
        expect(refused).toEqual([code]);
    } finally {
        dom.window.close();
    }
});
