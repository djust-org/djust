/**
 * LiveViews inside ordinary pages that htmx drives: views arrive, leave and
 * come back in HTML that djust did not render. Runs the built client in JSDOM
 * with a mock socket; `htmx:load` and `htmx:beforeRequest` are the events
 * htmx 2 sends.
 */

import { describe, it, expect, vi } from 'vitest';
import { PROTOCOL } from './_helpers.js';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');
const tick = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));
const VIEW = '<div id="one" dj-view="app.Counter" dj-lazy>Loading</div>';

function createPage(body, { htmx = null } = {}) {
    const dom = new JSDOM(`<!DOCTYPE html><html><body>${body}</body></html>`, {
        url: 'http://localhost/', runScripts: 'dangerously', pretendToBeVisual: true,
    });
    const win = dom.window;
    if (!win.CSS) win.CSS = {};
    if (!win.CSS.escape) win.CSS.escape = (v) => String(v).replace(/([^\w-])/g, '\\$1');
    const sockets = [];
    win.WebSocket = class MockWebSocket {
        constructor() {
            this.readyState = 0;
            this.sent = [];
            sockets.push(this);
            setTimeout(() => {
                this.readyState = 1;
                if (this.onopen) this.onopen({});
            }, 0);
        }
        send(data) { this.sent.push(JSON.parse(data)); }
        close() { this.readyState = 3; }
    };
    Object.assign(win.WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
    win.console = { log() {}, error() {}, warn() {}, debug() {}, info() {} };
    if (htmx) win.htmx = htmx;
    win.eval(clientCode);
    win.djust._routeMap = { '/live/': 'app.Live' };
    return { win, doc: win.document, sockets };
}

const recv = (ws, message) => ws.onmessage({ data: JSON.stringify(message) });

async function connected(page) {
    await tick(20);
    const ws = page.sockets[0];
    recv(ws, { type: 'connect', session_id: 's', protocol: PROTOCOL });
    await tick(20);
    return ws;
}

/** The addresses the client asked the server to mount, in order. */
function mounted(ws) {
    return ws.sent.flatMap((m) => {
        if (m.type === 'mount_batch') return m.views.map((v) => v.target_id);
        return m.type === 'mount' && m.target_id ? [m.target_id] : [];
    });
}

function swapIn(page, parent, html) {
    parent.innerHTML = html;
    const elt = parent.firstElementChild;
    elt.dispatchEvent(new page.win.CustomEvent('htmx:load', { bubbles: true, detail: { elt } }));
    return elt;
}

function boost(page, path, config = {}) {
    const event = new page.win.CustomEvent('htmx:beforeRequest', {
        bubbles: true,
        cancelable: true,
        detail: {
            requestConfig: { boosted: true, verb: 'get', ...config },
            pathInfo: { finalRequestPath: path },
        },
    });
    page.doc.body.dispatchEvent(event);
    return event.defaultPrevented;
}

describe('lazy views in HTML that htmx swaps in', () => {
    it('mounts a view that arrives in a swap', async () => {
        const page = createPage(`${VIEW}<div id="slot"></div>`);
        const ws = await connected(page);
        swapIn(page, page.doc.getElementById('slot'), VIEW.replace('one', 'two'));
        await tick(20);
        expect(mounted(ws)).toEqual(['one', 'two']);
    });

    it('mounts a new container that reuses the id of one that left', async () => {
        const page = createPage(`<div id="slot">${VIEW}</div>`);
        const ws = await connected(page);
        swapIn(page, page.doc.getElementById('slot'), VIEW);
        await tick(20);
        expect(mounted(ws)).toEqual(['one', 'one']);
    });

    it('does not mount a view twice when htmx reports it again', async () => {
        const page = createPage(VIEW);
        const ws = await connected(page);
        const elt = page.doc.getElementById('one');
        elt.dispatchEvent(new page.win.CustomEvent('htmx:load', { bubbles: true, detail: { elt } }));
        await tick(20);
        expect(mounted(ws)).toEqual(['one']);
    });

    it('mounts the saved copy of a live view that Back restores', async () => {
        const page = createPage(`<div id="slot">${VIEW}</div>`);
        const ws = await connected(page);
        const slot = page.doc.getElementById('slot');
        const saved = slot.innerHTML;
        slot.innerHTML = '';
        swapIn(page, slot, saved);
        await tick(20);
        expect(mounted(ws)).toEqual(['one', 'one']);
    });
});

describe('hx-* attributes in HTML that djust renders', () => {
    it('hands htmx the mounted view, and later only what a patch changed', async () => {
        const htmx = { process: vi.fn() };
        const page = createPage(VIEW, { htmx });
        const ws = await connected(page);
        recv(ws, {
            type: 'mount', target_id: 'one', view: 'app.Counter', version: 1, protocol: PROTOCOL,
            html: '<a id="load" dj-id="1" hx-get="/a/">load</a><p dj-id="2">text</p>',
        });
        await tick(20);
        expect(htmx.process).toHaveBeenCalled();

        htmx.process.mockClear();
        recv(ws, {
            type: 'render', target_id: 'one', version: 2,
            patches: [{ type: 'SetAttr', path: [0], d: '1', key: 'hx-get', value: '/b/' }],
        });
        await tick(20);
        const link = page.doc.getElementById('load');
        expect(link.getAttribute('hx-get')).toBe('/b/');
        expect(htmx.process.mock.calls).toEqual([[link]]);
    });
});

describe('links between ordinary pages and LiveView pages', () => {
    it('leaves a boosted link between two ordinary pages to htmx', async () => {
        const page = createPage(VIEW);
        await connected(page);
        expect(boost(page, '/other/')).toBe(false);
    });

    it('loads a LiveView page instead of swapping its body in', async () => {
        const page = createPage(VIEW);
        await connected(page);
        expect(boost(page, '/live/?tab=1')).toBe(true);
        expect(boost(page, '/live/', { boosted: false })).toBe(false);
        expect(boost(page, '/live/', { verb: 'post' })).toBe(false);
    });

    it('loads the next page when the current one is a LiveView', async () => {
        const page = createPage('<div dj-view="app.Live" dj-root>live</div>');
        await connected(page);
        expect(boost(page, '/other/')).toBe(true);
    });

    it('does not replace a page view the page does not have', async () => {
        const page = createPage(VIEW);
        const ws = await connected(page);
        page.win.djust.navigation.handleNavigation({
            type: 'navigation', action: 'live_redirect', path: '/live/',
        });
        expect(ws.sent.filter((m) => m.type === 'live_redirect_mount')).toEqual([]);
        expect(page.win.location.pathname).toBe('/');
    });

    it('leaves Back between ordinary pages to htmx', async () => {
        const page = createPage(VIEW);
        const ws = await connected(page);
        recv(ws, {
            type: 'mount', target_id: 'one', view: 'app.Counter', version: 1,
            protocol: PROTOCOL, html: '<p>0</p>',
        });
        await tick(20);
        const before = ws.sent.length;
        page.win.dispatchEvent(new page.win.PopStateEvent('popstate', { state: { htmx: true } }));
        await tick(20);
        expect(ws.sent.slice(before).filter((m) => m.type === 'url_change')).toEqual([]);
    });
});
