/**
 * Tests for dj-lock — prevent concurrent execution of event handlers.
 *
 * <button dj-click="save" dj-lock>Save</button>
 * Disables element until server response arrives, preventing rapid double-clicks.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'fs';
import { setTimeout as nativeSleep } from 'node:timers/promises';

const clientCode = readFileSync('./python/djust/static/djust/client.js', 'utf-8');

function createTestEnv(bodyHtml) {
    const dom = new JSDOM(
        `<!DOCTYPE html><html><body>${bodyHtml}</body></html>`,
        { runScripts: 'dangerously', url: 'http://localhost/' }
    );

    dom.window.eval(`
        window.WebSocket = class {
            constructor() { this.readyState = 0; }
            send() {}
            close() {}
        };
        window.DJUST_USE_WEBSOCKET = false;
        window.location.reload = function() {};
        Object.defineProperty(document, 'hidden', {
            value: false, writable: true, configurable: true
        });

        window._testFetchCalls = [];
        window._mockVersion = 0;
        window.fetch = async function(url, opts) {
            window._mockVersion++;
            var eventName = (opts && opts.headers && opts.headers["X-Djust-Event"]) || "";
            var body = {};
            try { body = JSON.parse((opts && opts.body) || "{}"); } catch(e) {}
            window._testFetchCalls.push({ eventName: eventName, body: body });
            return { ok: true, json: async function() { return { patches: [], version: window._mockVersion }; } };
        };
    `);

    return dom;
}

function initClient(dom) {
    dom.window.eval(clientCode);
    dom.window.document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
}

function getFetchCalls(dom) {
    return dom.window._testFetchCalls;
}

describe('dj-lock', () => {
    beforeEach(() => {
        vi.restoreAllMocks();
    });

    it('locks button element on click and sets data-djust-locked', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <button dj-click="save" dj-lock>Save</button>
            </div>
        `);
        initClient(dom);

        const btn = dom.window.document.querySelector('button[dj-click]');
        btn.click();

        // Should be locked immediately
        expect(btn.hasAttribute('data-djust-locked')).toBe(true);
        expect(btn.disabled).toBe(true);
    });

    it('ignores subsequent clicks while locked', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <button dj-click="save" dj-lock>Save</button>
            </div>
        `);
        initClient(dom);

        const btn = dom.window.document.querySelector('button[dj-click]');

        // First click — locks the element
        btn.click();

        // Second click immediately — should be ignored because data-djust-locked is set
        // (no sleep so response hasn't arrived to unlock yet)
        btn.click();

        await nativeSleep(200);

        // Only one event should have been sent
        expect(getFetchCalls(dom).length).toBe(1);
    });

    it('unlocks element after server response', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <button dj-click="save" dj-lock>Save</button>
            </div>
        `);
        initClient(dom);

        const btn = dom.window.document.querySelector('button[dj-click]');
        btn.click();

        expect(btn.hasAttribute('data-djust-locked')).toBe(true);
        expect(btn.disabled).toBe(true);

        // Wait for response
        await nativeSleep(200);

        expect(btn.hasAttribute('data-djust-locked')).toBe(false);
        expect(btn.disabled).toBe(false);
    });

    it('applies CSS class djust-locked on non-button elements', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <div dj-click="toggle" dj-lock>Toggle</div>
            </div>
        `);
        initClient(dom);

        const div = dom.window.document.querySelector('div[dj-click]');
        div.click();

        expect(div.hasAttribute('data-djust-locked')).toBe(true);
        expect(div.classList.contains('djust-locked')).toBe(true);
        // Non-form elements don't use disabled property
        expect(div.disabled).toBeUndefined();
    });

    it('removes CSS class from non-button elements after response', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <div dj-click="toggle" dj-lock>Toggle</div>
            </div>
        `);
        initClient(dom);

        const div = dom.window.document.querySelector('div[dj-click]');
        div.click();

        expect(div.classList.contains('djust-locked')).toBe(true);

        await nativeSleep(200);

        expect(div.classList.contains('djust-locked')).toBe(false);
        expect(div.hasAttribute('data-djust-locked')).toBe(false);
    });

    it('does not lock element without dj-lock attribute', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <button dj-click="save">Save</button>
            </div>
        `);
        initClient(dom);

        const btn = dom.window.document.querySelector('button[dj-click]');
        btn.click();

        expect(btn.hasAttribute('data-djust-locked')).toBe(false);
        expect(btn.disabled).toBe(false);
    });

    it('locks form submit buttons with dj-lock on form', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <form dj-submit="save" dj-lock>
                    <input name="title" value="Test" />
                    <button type="submit">Save</button>
                </form>
            </div>
        `);
        initClient(dom);

        const form = dom.window.document.querySelector('form');
        form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }));

        expect(form.hasAttribute('data-djust-locked')).toBe(true);

        await nativeSleep(200);

        expect(form.hasAttribute('data-djust-locked')).toBe(false);
    });

    it('locks dj-change element with dj-lock', async () => {
        const dom = createTestEnv(`
            <div dj-view="app.View">
                <select dj-change="update_filter" dj-lock>
                    <option value="a">A</option>
                    <option value="b">B</option>
                </select>
            </div>
        `);
        initClient(dom);

        const select = dom.window.document.querySelector('select');
        select.value = 'b';
        select.dispatchEvent(new dom.window.Event('change', { bubbles: true }));

        expect(select.hasAttribute('data-djust-locked')).toBe(true);
        expect(select.disabled).toBe(true);

        await nativeSleep(200);

        expect(select.hasAttribute('data-djust-locked')).toBe(false);
        expect(select.disabled).toBe(false);
    });
});

describe('dj-lock with dj-confirm', () => {
    it.each([
        ['click', '<button id="t" dj-click="remove" dj-lock dj-confirm="Sure?">x</button>'],
        ['submit', '<form id="t" dj-submit="remove" dj-lock dj-confirm="Sure?"></form>'],
        ['change', '<input id="t" dj-change="remove" dj-lock dj-confirm="Sure?">'],
    ])('Cancel leaves the control unlocked and a later accept sends the event (%s)', async (type, html) => {
        const dom = createTestEnv(`<div dj-view="app.View">${html}</div>`);
        initClient(dom);
        const answers = [false, true];
        dom.window.confirm = () => answers.shift();
        const el = dom.window.document.getElementById('t');
        const fire = () => el.dispatchEvent(new dom.window.Event(type, { bubbles: true, cancelable: true }));

        fire();
        await nativeSleep(20);
        expect(el.hasAttribute('data-djust-locked')).toBe(false);
        expect(getFetchCalls(dom).length).toBe(0);

        fire();
        expect(el.hasAttribute('data-djust-locked')).toBe(true);
        await nativeSleep(50);
        expect(getFetchCalls(dom).length).toBe(1);
    });

    it('a locked control does not ask again', async () => {
        const dom = createTestEnv(
            '<div dj-view="app.View"><form id="t" dj-submit="save" dj-lock dj-confirm="Sure?"></form></div>');
        initClient(dom);
        let asked = 0;
        dom.window.confirm = () => { asked += 1; return true; };
        const el = dom.window.document.getElementById('t');
        for (let i = 0; i < 2; i++) {
            el.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }));
        }
        await nativeSleep(50);
        expect(asked).toBe(1);
    });
});

describe('dj-lock and dj-disable-with after an answer that is not a render', () => {
    async function mountedSocket() {
        const dom = createTestEnv(`
            <div dj-view="app.View" dj-root><button id="t" dj-click="save" dj-lock dj-disable-with="Saving...">Save</button></div>
        `);
        dom.window.eval(`
            window._sent = [];
            window.WebSocket = class {
                static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
                constructor() { this.readyState = 1; }
                send(data) { window._sent.push(JSON.parse(data)); }
                close() {}
            };
        `);
        dom.window.console.error = () => {};
        dom.window.console.warn = () => {};
        initClient(dom);
        const ws = new dom.window.djust.LiveViewWebSocket();
        dom.window.djust.liveViewInstance = ws;
        ws.enabled = true;
        ws.ws = new dom.window.WebSocket();
        ws.viewMounted = true;
        await ws.handleMessage({ type: 'mount', view: 'app.View', version: 1 });
        const btn = dom.window.document.getElementById('t');
        // What a click does, without depending on which transport the page chose.
        const press = () => {
            btn.setAttribute('data-djust-locked', '');
            btn.setAttribute('data-djust-original-text', btn.textContent);
            btn.textContent = 'Saving...';
            btn.disabled = true;
            ws.sendEvent('save', {}, btn);
            return dom.window._sent.filter(m => m.type === 'event').pop().ref;
        };
        const released = () => !btn.disabled && !btn.hasAttribute('data-djust-locked') && btn.textContent === 'Save';
        return { ws, press, released };
    }

    it.each([
        ['an error that names the event', ref => ({ type: 'error', error: 'boom', ref })],
        ['an error that names no event', () => ({ type: 'error', error: 'boom' })],
        ['a rate limit that names the event', ref => ({ type: 'rate_limit_exceeded', message: 'slow down', ref })],
        ['a rate limit that names no event', () => ({ type: 'rate_limit_exceeded', message: 'slow down' })],
    ])('%s releases the control', async (_name, answer) => {
        const { ws, press, released } = await mountedSocket();
        const ref = press();
        expect(released()).toBe(false);
        await ws.handleMessage(answer(ref));
        expect(released()).toBe(true);
    });

    it('a lost connection releases the control', async () => {
        const { ws, press, released } = await mountedSocket();
        press();
        ws.disconnect();
        expect(released()).toBe(true);
    });

    it('failed background work releases the control when its batch completes', async () => {
        const { ws, press, released } = await mountedSocket();
        const ref = press();
        await ws.handleMessage({ type: 'render', ref, async_pending: true, async_batch: 'b1' });
        expect(released()).toBe(false);
        await ws.handleMessage({ type: 'error', error: 'boom', source: 'async' });
        await ws.handleMessage({ type: 'async_complete', async_batch: 'b1' });
        expect(released()).toBe(true);
    });

    it('a failed HTTP request releases the control', async () => {
        const dom = createTestEnv(
            '<div dj-view="app.View"><button id="t" dj-click="save" dj-lock dj-disable-with="Saving...">Save</button></div>');
        dom.window.eval('window.fetch = async () => ({ ok: false, status: 500, json: async () => ({ error: "boom" }) });');
        dom.window.console.error = () => {};
        initClient(dom);
        const btn = dom.window.document.getElementById('t');
        btn.click();
        expect(btn.disabled).toBe(true);
        await nativeSleep(50);
        expect(btn.disabled).toBe(false);
        expect(btn.hasAttribute('data-djust-locked')).toBe(false);
        expect(btn.textContent).toBe('Save');
    });
});
