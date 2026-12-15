/**
 * #4438: `dj-loading.disable` follows each action, not the handler name.
 *
 * Two actions for one handler, the first without a trigger
 * (`handleEvent('save', {})`) and the second naming the button: before the
 * fix the button stayed `disabled` after both were answered. The trigger-less
 * completion saw the button's action still pending and returned without
 * ending its own entry, so the page scope stayed "loading" and re-disabled
 * the button when its own action finished.
 *
 * Every order runs over the real WebSocket client, with and without a
 * page-mount hold in front of the sends (#4425).
 */

import { describe, it, expect, vi } from 'vitest';
import { JSDOM, VirtualConsole } from 'jsdom';
import fs from 'fs';
import { PROTOCOL } from './_helpers.js';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

const BODY = '<div dj-view="test.V" dj-root>'
    + '<button id="btn" dj-click="save" dj-loading.disable>go</button>'
    + '<span id="busy" dj-loading="save">Saving</span></div>';

async function page() {
    const dom = new JSDOM(
        `<!DOCTYPE html><html><head></head><body>${BODY}</body></html>`,
        { runScripts: 'dangerously', url: 'http://localhost/items/', pretendToBeVisual: true,
            virtualConsole: new VirtualConsole() },
    );
    const { window } = dom;
    const sockets = [];
    const sent = [];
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
        send(message) { sent.push(JSON.parse(message)); }
        close() { this.readyState = MockWebSocket.CLOSED; }
    }
    window.WebSocket = MockWebSocket;
    window.console = { log() {}, warn() {}, debug() {}, info() {}, error() {} };
    window.fetch = vi.fn(async () => ({
        ok: true, status: 200, headers: { get: () => null },
        clone() { return this; },
        json: async () => ({ type: 'render', effects: [] }),
    }));
    window.eval(clientCode);
    for (let i = 0; i < 50 && !window.djustInitialized; i++) await new Promise(r => setTimeout(r, 0));
    expect(window.djustInitialized).toBe(true);
    const lv = window.djust.liveViewInstance;
    const flush = async () => {
        for (let i = 0; i < 5; i++) await new Promise(r => window.setTimeout(r, 0));
    };
    const mount = async () => {
        sockets[0].readyState = 1;
        sockets[0].onopen({});
        await lv.handleMessage({ type: 'connect', protocol: PROTOCOL, session_id: 's' });
        await lv.handleMessage({ type: 'mount', view: 'test.V', protocol: PROTOCOL, version: 1 });
        await flush();
    };
    const events = () => sent.filter(f => f.type === 'event');
    const answer = (event) => lv.handleMessage({ type: 'render', ref: event.ref, effects: [] });
    return { dom, window, lv, mount, events, answer, flush };
}

const ORDERS = {
    'trigger-less first': btn => [{}, { _targetElement: btn }],
    'button first': btn => [{ _targetElement: btn }, {}],
    'both name the button': btn => [{ _targetElement: btn }, { _targetElement: btn }],
};

describe('#4438 dj-loading.disable with two actions for one handler', () => {
    for (const held of [false, true]) {
        for (const [order, params] of Object.entries(ORDERS)) {
            for (const answerOrder of ['in order', 'reversed']) {
                it(`${held ? 'held until the mount' : 'mounted'}, ${order}, answered ${answerOrder}`, async () => {
                    const ctx = await page();
                    const { window } = ctx;
                    try {
                        const btn = window.document.getElementById('btn');
                        const busy = window.document.getElementById('busy');
                        if (!held) await ctx.mount();
                        const actions = params(btn).map(p => window.djust.handleEvent('save', p));
                        await ctx.flush();
                        if (held) await ctx.mount();
                        const evs = ctx.events();
                        expect(evs).toHaveLength(2);
                        expect(btn.disabled).toBe(true);
                        const [first, second] = answerOrder === 'in order' ? evs : [...evs].reverse();
                        await ctx.answer(first);
                        await ctx.flush();
                        // One action still in flight: the page stays loading.
                        expect(busy.style.display).toBe('block');
                        await ctx.answer(second);
                        await Promise.all(actions);
                        await ctx.flush();
                        expect(btn.disabled).toBe(false);
                        expect(btn.classList.contains('djust-loading')).toBe(false);
                        expect(busy.style.display).toBe('none');
                        expect(window.djust.globalLoadingManager.pendingEvents.has('save')).toBe(false);
                    } finally { ctx.dom.window.close(); }
                });
            }
        }
    }

    it('a trigger-less completion does not end the button\'s action still in flight', async () => {
        const ctx = await page();
        const { window } = ctx;
        try {
            const btn = window.document.getElementById('btn');
            await ctx.mount();
            const actions = [
                window.djust.handleEvent('save', {}),
                window.djust.handleEvent('save', { _targetElement: btn }),
            ];
            await ctx.flush();
            const [bare, withButton] = ctx.events();
            await ctx.answer(bare);
            await ctx.flush();
            expect(btn.disabled).toBe(true);
            expect(btn.classList.contains('djust-loading')).toBe(true);
            await ctx.answer(withButton);
            await Promise.all(actions);
            await ctx.flush();
            expect(btn.disabled).toBe(false);
        } finally { ctx.dom.window.close(); }
    });
    it('a background batch for the button holds only the button, not a trigger-less action', async () => {
        const ctx = await page();
        const { window, lv } = ctx;
        try {
            const btn = window.document.getElementById('btn');
            await ctx.mount();
            const actions = [
                window.djust.handleEvent('save', {}),
                window.djust.handleEvent('save', { _targetElement: btn }),
            ];
            await ctx.flush();
            const [bare, withButton] = ctx.events();
            // The button's action keeps working in the background (#4309).
            await lv.handleMessage({ type: 'render', ref: withButton.ref, effects: [],
                async_pending: true, async_batch: 'b1' });
            await ctx.answer(bare);
            await Promise.all(actions);
            await ctx.flush();
            expect(btn.disabled).toBe(true);
            await lv.handleMessage({ type: 'async_complete', async_batch: 'b1' });
            await ctx.flush();
            expect(btn.disabled).toBe(false);
            expect(window.djust.globalLoadingManager.pendingEvents.has('save')).toBe(false);
        } finally { ctx.dom.window.close(); }
    });
});
