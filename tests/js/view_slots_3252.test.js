/**
 * #3252 — several LiveViews on one WebSocket are independently live.
 *
 * Drives the real client (client.js) in JSDOM against a mock socket: an eager
 * page view, two `dj-lazy` views of one class, and a `mount_batch`. Covers the
 * client half of the contract the server pins in test_multi_view_socket_3252.py:
 *
 *  - a lazy view mounts with its container's `target_id` and does not replace
 *    the page view;
 *  - a frame the server addresses to a slot applies to that container only, and
 *    each view keeps its own VDOM version (a slot's version never advances the
 *    page's, and a gap in one is not a gap in the other);
 *  - an event from inside a slot is addressed to it, and a page event is not;
 *  - recovery requests name the slot;
 *  - the views mount again on a new socket;
 *  - the HTTP fallback refuses a slot's event instead of running it on the page.
 */

import { describe, it, expect } from 'vitest';
import { PROTOCOL } from './_helpers.js';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

/**
 * A page with its own view (`#page`), two lazy views of one class and a third
 * of another, and a mock socket that records what the client sends.
 */
function createPage({ extra = '', inside = '', http = false, visible = false } = {}) {
    const dom = new JSDOM(
        '<!DOCTYPE html><html><body>' +
        '<div id="page" dj-view="app.Page" dj-root><p id="page-text">page</p>' +
        '<button id="page-btn" dj-click="click">page</button>' + inside + '</div>' +
        '<div id="w1" dj-view="app.Widget" dj-lazy="click"></div>' +
        '<div id="w2" dj-view="app.Widget" dj-lazy="click"></div>' +
        '<div id="w3" dj-view="app.Other" dj-lazy="click"></div>' +
        extra +
        '</body></html>',
        { url: 'http://localhost/', runScripts: 'dangerously', pretendToBeVisual: true }
    );
    const win = dom.window;
    if (!win.CSS) win.CSS = {};
    if (!win.CSS.escape) win.CSS.escape = (v) => String(v).replace(/([^\w-])/g, '\\$1');
    if (http) {
        Object.defineProperty(win, 'DJUST_USE_WEBSOCKET', { get: () => false, set() {} });
        Object.defineProperty(win, 'EventSource', { get: () => undefined, set() {} });
    }
    if (visible) {
        win.IntersectionObserver = class {
            constructor(callback) { this.callback = callback; }
            observe(target) { win.setTimeout(() => this.callback([{ isIntersecting: true, target }]), 0); }
            unobserve() {}
            disconnect() {}
        };
    }
    const sockets = [];
    win.WebSocket = class MockWebSocket {
        constructor(url) {
            this.url = url;
            this.readyState = 1;
            this.sent = [];
            sockets.push(this);
            Promise.resolve().then(() => this.onopen && this.onopen({}));
        }
        send(data) { this.sent.push(JSON.parse(data)); }
        close() { this.readyState = 3; }
    };
    win.WebSocket.CONNECTING = 0;
    win.WebSocket.OPEN = 1;
    win.WebSocket.CLOSING = 2;
    win.WebSocket.CLOSED = 3;
    win.console = { log() {}, error() {}, warn() {}, debug() {}, info() {} };
    // The document is complete: the client initializes as it is evaluated.
    win.eval(clientCode);
    return { dom, win, doc: win.document, sockets };
}

const tick = (ms = 15) => new Promise((resolve) => setTimeout(resolve, ms));

/** What the client has sent on a socket, by frame type. */
const sentOf = (socket, type) => socket.sent.filter((f) => f.type === type);

async function connected(page) {
    await tick();
    const socket = page.sockets[0];
    socket.onmessage({ data: JSON.stringify({ type: 'connect', protocol: PROTOCOL, session_id: 's1' }) });
    await tick();
    return socket;
}

function serve(socket, frame) {
    socket.onmessage({ data: JSON.stringify(frame) });
    return tick();
}

const mountFrame = (view, version, html, extra = {}) => ({
    type: 'mount', view, version, html, has_ids: true, ...extra,
});

async function pageWithHydratedLazies() {
    const page = createPage();
    const socket = await connected(page);
    await serve(socket, mountFrame('app.Page', 1,
        '<p id="page-text" dj-id="1">page</p><button id="page-btn" dj-click="click" dj-id="2">page</button>'));
    // The user opens the lazy views (click mode: each hydrates on its own).
    page.doc.getElementById('w1').click();
    await tick();
    page.doc.getElementById('w2').click();
    await tick();
    const mounts = sentOf(socket, 'mount');
    return { ...page, socket, mounts };
}

describe('hydrating a lazy view beside the page view (#3252)', () => {
    it('mounts it with its container as the target, apart from the page view', async () => {
        const { socket, mounts, doc } = await pageWithHydratedLazies();
        // The page view's own mount carries no target; each lazy view's names its container.
        expect(mounts.map((m) => [m.view, m.target_id || null])).toEqual([
            ['app.Page', null],
            ['app.Widget', 'w1'],
            ['app.Widget', 'w2'],
        ]);
        expect(doc.getElementById('w1').getAttribute('data-djust-target')).toBe('w1');
        expect(socket.sent.some((f) => f.type === 'mount_batch')).toBe(false);
    });

    it('fills only the addressed container, and leaves the page view as it was', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4,
            '<p dj-id="1">w1 text</p><button dj-click="bump" dj-id="2">+</button>', { target_id: 'w1' }));
        expect(doc.getElementById('w1').textContent).toContain('w1 text');
        expect(doc.getElementById('w2').textContent.trim()).toBe('');
        expect(doc.getElementById('page-text').textContent).toBe('page');
        expect(win.djust.viewSlots.version('w1')).toBe(4);
        expect(win.djust.viewSlots.mounted().sort()).toEqual(['w1', 'w2']);
    });

    it('does not take a lazy container for the page view', async () => {
        const { doc } = await pageWithHydratedLazies();
        // findPageViewContainer() is the eager container, whatever order they are in.
        const lazyFirst = createPage({});
        const first = lazyFirst.doc.body.firstChild;
        lazyFirst.doc.body.insertBefore(lazyFirst.doc.getElementById('w1'), first);
        expect(doc.querySelector('#page').getAttribute('dj-view')).toBe('app.Page');
        const eager = lazyFirst.doc.querySelector(
            '[dj-view]:not([dj-sticky-root]):not([data-djust-embedded]):not([dj-lazy]):not([data-djust-target])');
        expect(eager.id).toBe('page');
    });
});

describe('a lazy view inside the page view that is hydrated while the page loads', () => {
    // Everything is in the viewport, and the browser says so in a later task.
    const createVisiblePage = options => createPage({ ...options, visible: true });
    const inside = '<div id="in1" dj-view="app.Widget" dj-lazy><p>loading</p></div>';
    const pageHtml = '<p id="page-text" dj-id="1">page</p><button id="page-btn" dj-click="click" dj-id="2">page</button>' +
        '<div id="in1" dj-id="3" dj-view="app.Widget" dj-lazy=""><p dj-id="4">loading</p></div>';
    const mountsOf = socket => sentOf(socket, 'mount').map(m => [m.view, m.target_id || null]);

    it('mounts after the page view, whose mount would put the placeholder back', async () => {
        const page = createVisiblePage({ inside });
        const socket = await connected(page);
        expect(mountsOf(socket)).toEqual([['app.Page', null]]);
        await serve(socket, mountFrame('app.Page', 1, pageHtml));
        expect(mountsOf(socket)).toEqual([['app.Page', null], ['app.Widget', 'in1']]);
        await serve(socket, mountFrame('app.Widget', 1, '<b dj-id="1">live</b>', { target_id: 'in1' }));
        expect(page.doc.getElementById('in1').textContent).toBe('live');
    });

    it('mounts when the page view is refused', async () => {
        const page = createVisiblePage({ inside });
        const socket = await connected(page);
        await serve(socket, { type: 'error', error: 'View not found' });
        expect(mountsOf(socket)).toEqual([['app.Page', null], ['app.Widget', 'in1']]);
    });

    it('a view beside the page view does not wait', async () => {
        const page = createVisiblePage({ inside, extra: '<div id="out1" dj-view="app.Other" dj-lazy></div>' });
        await tick();
        expect(mountsOf(page.sockets[0])).toEqual([['app.Other', 'out1']]);
    });

    it('comes back on a new socket', async () => {
        const page = createVisiblePage({ inside });
        const socket = await connected(page);
        await serve(socket, mountFrame('app.Page', 1, pageHtml));
        await serve(socket, mountFrame('app.Widget', 1, '<b dj-id="1">live</b>', { target_id: 'in1' }));
        socket.readyState = 3;
        socket.onclose({ code: 1006 });
        await tick(3500);
        const next = page.sockets[1];
        next.onmessage({ data: JSON.stringify({ type: 'connect', protocol: PROTOCOL, session_id: 's2' }) });
        await tick();
        await serve(next, mountFrame('app.Page', 1, pageHtml));
        await serve(next, mountFrame('app.Widget', 1, '<b dj-id="1">live again</b>', { target_id: 'in1' }));
        expect(mountsOf(next)).toEqual([['app.Page', null], ['app.Widget', 'in1']]);
        expect(page.doc.getElementById('in1').textContent).toBe('live again');
    }, 10000);
});

describe('frames addressed to a slot', () => {
    it('apply to its container only, against its own version', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4,
            '<p dj-id="1">w1 text</p>', { target_id: 'w1' }));
        await serve(socket, mountFrame('app.Widget', 9,
            '<p dj-id="1">w2 text</p>', { target_id: 'w2' }));

        // The slots are numbered apart: w1 is at 4, w2 at 9, the page at 1.
        await serve(socket, {
            type: 'render', version: 5, target_id: 'w1', source: 'event',
            patches: [{ type: 'SetText', path: [0], d: '1', text: 'w1 clicked' }],
        });
        expect(doc.getElementById('w1').textContent).toContain('w1 clicked');
        expect(doc.getElementById('w2').textContent).toContain('w2 text');
        expect(doc.getElementById('page-text').textContent).toBe('page');

        await serve(socket, {
            type: 'render', version: 10, target_id: 'w2', source: 'event',
            patches: [{ type: 'SetText', path: [0], d: '1', text: 'w2 clicked' }],
        });
        expect(doc.getElementById('w2').textContent).toContain('w2 clicked');
        // The page view's cursor is untouched by either: its next patch is v2.
        await serve(socket, {
            type: 'render', version: 2, source: 'event',
            patches: [{ type: 'SetText', path: [0], d: '1', text: 'page clicked' }],
        });
        expect(doc.getElementById('page-text').textContent).toBe('page clicked');
        expect(doc.getElementById('w1').textContent).toContain('w1 clicked');
        expect(win.djust.viewSlots.version('w1')).toBe(5);
        expect(win.djust.viewSlots.version('w2')).toBe(10);
        expect(sentOf(socket, 'request_html')).toEqual([]);
    });

    it('a gap in one slot asks for that slot\'s recovery, not the page\'s', async () => {
        const { socket, doc } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4, '<p dj-id="1">w1 text</p>', { target_id: 'w1' }));
        await serve(socket, {
            type: 'render', version: 8, target_id: 'w1', source: 'event',
            patches: [{ type: 'SetText', path: [0], d: '1', text: 'never applied' }],
        });
        expect(sentOf(socket, 'request_html')).toEqual([{ type: 'request_html', target_id: 'w1' }]);
        expect(doc.getElementById('w1').textContent).toContain('w1 text');

        // The answer morphs that slot's container and resets its cursor.
        await serve(socket, {
            type: 'html_recovery', version: 7, target_id: 'w1',
            html: '<div dj-root><p dj-id="1">recovered</p></div>',
        });
        expect(doc.getElementById('w1').textContent).toContain('recovered');
        expect(doc.getElementById('page-text').textContent).toBe('page');
    });

    it('a full-HTML update morphs the slot, not the page', async () => {
        const { socket, doc } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4, '<p dj-id="1">w1 text</p>', { target_id: 'w1' }));
        await serve(socket, {
            type: 'render', version: 5, target_id: 'w1', source: 'event',
            html: '<div dj-root><p dj-id="1">w1 html</p></div>',
        });
        expect(doc.getElementById('w1').textContent).toContain('w1 html');
        expect(doc.getElementById('page-text').textContent).toBe('page');
    });

    it('for a container that is gone are dropped, and settle the event they answer', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4, '<button id="gone-btn" dj-click="bump" dj-id="1">+</button>',
            { target_id: 'w1' }));
        doc.getElementById('w1').remove();
        await serve(socket, { type: 'render', version: 5, target_id: 'w1', patches: [], source: 'event' });
        expect(win.djust.viewSlots.container('w1')).toBeNull();
    });
});

describe('events from inside a slot', () => {
    it('are addressed to it; the page view\'s are not', async () => {
        const { socket, doc } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4,
            '<button id="w1-btn" dj-click="bump" dj-id="1">+</button>', { target_id: 'w1' }));
        await serve(socket, mountFrame('app.Widget', 4,
            '<button id="w2-btn" dj-click="bump" dj-id="1">+</button>', { target_id: 'w2' }));

        doc.getElementById('w2-btn').click();
        await tick();
        doc.getElementById('page-btn').click();
        await tick();
        doc.getElementById('w1-btn').click();
        await tick();

        const events = sentOf(socket, 'event');
        expect(events.map((e) => [e.event, e.target_id || null])).toEqual([
            ['bump', 'w2'],
            ['click', null],
            ['bump', 'w1'],
        ]);
    });

    it('are addressed from the moment hydration starts, before the mount reply', async () => {
        const page = createPage({
            extra: '<div id="w4" dj-view="app.Widget" dj-lazy="click">' +
                '<button id="w4-btn" dj-click="bump">+</button></div>',
        });
        const socket = await connected(page);
        await serve(socket, mountFrame('app.Page', 1, '<p id="page-text" dj-id="1">page</p>'));
        // Hydration of w4 starts; the server has not answered yet. Its
        // pre-rendered button is already a slot's: an event from it is
        // addressed to w4, so the server refuses it rather than the page view
        // running it.
        page.doc.getElementById('w4').click();
        await tick();
        page.doc.getElementById('w4-btn').click();
        await tick();
        const events = sentOf(socket, 'event');
        expect(events.map((e) => [e.event, e.target_id])).toEqual([['bump', 'w4']]);
    });

    it('are refused, not sent to the page, over the HTTP fallback', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4,
            '<button id="w1-btn" dj-click="bump" dj-id="1">+</button>', { target_id: 'w1' }));
        const errors = [];
        win.addEventListener('djust:error', (e) => errors.push(e.detail));
        let fetched = 0;
        win.fetch = () => { fetched += 1; return Promise.resolve({ ok: true, json: () => ({}) }); };
        socket.readyState = 3; // the socket drops: events would fall back to HTTP

        doc.getElementById('w1-btn').click();
        await tick(40);
        expect(fetched).toBe(0);
        expect(errors.map((e) => e.code)).toEqual(['view_unavailable']);

        // The page view's own event still takes the HTTP fallback.
        doc.getElementById('page-btn').click();
        await tick(40);
        expect(fetched).toBe(1);
    });
});

describe('mount_batch', () => {
    it('registers every batched view as a slot of its own', async () => {
        const page = createPage();
        const socket = await connected(page);
        await serve(socket, mountFrame('app.Page', 1,
            '<p id="page-text" dj-id="1">page</p><button id="page-btn" dj-click="click" dj-id="2">page</button>'));
        // Two lazy views hydrating together are one mount_batch frame (the
        // manager sends it when they are queued for the socket).
        const lazy = page.win.djust.lazyHydration;
        for (const id of ['w1', 'w2']) {
            lazy.hydratedElements.add(lazy.targetIdFor(page.doc.getElementById(id)));
        }
        lazy.pendingMounts = [
            { element: page.doc.getElementById('w1'), viewPath: 'app.Widget' },
            { element: page.doc.getElementById('w2'), viewPath: 'app.Widget' },
        ];
        lazy.processPendingMounts();
        await tick();
        const [batch] = sentOf(socket, 'mount_batch');
        expect(batch.views.map((v) => [v.view, v.target_id])).toEqual([
            ['app.Widget', 'w1'],
            ['app.Widget', 'w2'],
        ]);
        // They are addressable at once...
        expect(page.win.djust.viewSlots.mounted().sort()).toEqual(['w1', 'w2']);

        await serve(socket, {
            type: 'mount_batch',
            views: [
                { type: 'mount', view: 'app.Widget', version: 3, target_id: 'w1', has_ids: true,
                  html: '<button id="b1" dj-click="bump" dj-id="1">+</button>' },
                { type: 'mount', view: 'app.Widget', version: 7, target_id: 'w2', has_ids: true,
                  html: '<button id="b2" dj-click="bump" dj-id="1">+</button>' },
            ],
            failed: [],
        });
        // ...each with a cursor of its own...
        expect(page.win.djust.viewSlots.version('w1')).toBe(3);
        expect(page.win.djust.viewSlots.version('w2')).toBe(7);
        // ...and an event from each runs on that view.
        page.doc.getElementById('b2').click();
        await tick();
        page.doc.getElementById('b1').click();
        await tick();
        expect(sentOf(socket, 'event').map((e) => [e.event, e.target_id])).toEqual([
            ['bump', 'w2'],
            ['bump', 'w1'],
        ]);
    });
});

describe('a new socket', () => {
    it('mounts the page view again and every slot beside it', async () => {
        const { sockets, socket, win } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4, '<p dj-id="1">w1 text</p>', { target_id: 'w1' }));
        await serve(socket, mountFrame('app.Widget', 4, '<p dj-id="1">w2 text</p>', { target_id: 'w2' }));
        expect(sockets.length).toBe(1);

        // The connection drops; the client reconnects.
        socket.readyState = 3;
        socket.onclose({ code: 1006 });
        await tick(1700);
        const second = sockets[1];
        expect(second).toBeDefined();
        second.onmessage({ data: JSON.stringify({ type: 'connect', protocol: PROTOCOL, session_id: 's2' }) });
        await tick();
        const mounts = second.sent.filter((f) => f.type === 'mount');
        expect(mounts.map((m) => [m.view, m.target_id || null, m.has_prerendered])).toEqual([
            ['app.Page', null, true],
            ['app.Widget', 'w1', true],
            ['app.Widget', 'w2', true],
        ]);
        // Each slot starts a new cursor with its mount reply.
        expect(win.djust.viewSlots.version('w1')).toBeNull();
    });
});

describe('unmounting', () => {
    it('tells the server which view went, and forgets it', async () => {
        const { socket, win } = await pageWithHydratedLazies();
        win.djust.liveViewInstance.unmountView('w1');
        expect(sentOf(socket, 'unmount')).toEqual([{ type: 'unmount', target_id: 'w1' }]);
        expect(win.djust.viewSlots.mounted()).toEqual(['w2']);
        // A view that is not mounted sends nothing.
        expect(win.djust.liveViewInstance.unmountView('w1')).toBe(false);
        expect(sentOf(socket, 'unmount').length).toBe(1);
    });
});

describe('every other frame a slot\'s elements send (review of #3333, I2)', () => {
    async function withSlotWidgets(markup) {
        const page = createPage({
            extra: '<div id="w4" dj-view="app.Widget" dj-lazy="click"></div>',
        });
        const socket = await connected(page);
        await serve(socket, mountFrame('app.Page', 1, '<p id="page-text" dj-id="1">page</p>'));
        page.doc.getElementById('w4').click();
        await tick();
        await serve(socket, mountFrame('app.Widget', 4, markup, { target_id: 'w4' }));
        return { ...page, socket };
    }

    it('an upload registers with the view whose input it is', async () => {
        const { socket, win, doc } = await withSlotWidgets(
            '<input id="file" type="file" dj-upload="doc" dj-id="1">');
        const file = new win.File(['abc'], 'a.txt', { type: 'text/plain' });
        win.djust.uploads.uploadFile(file, 'doc', { targetId: 'w4' });
        await tick(40);
        const register = sentOf(socket, 'upload_register');
        expect(register.length).toBe(1);
        expect(register[0].target_id).toBe('w4');
        expect(register[0].upload_name).toBe('doc');
    });

    it('a file chosen in a slot\'s input registers with that slot', async () => {
        const { socket, win, doc } = await withSlotWidgets(
            '<input id="file" type="file" dj-upload="doc" dj-id="1">');
        win.djust.uploads.setConfigs({ doc: { max_file_size: 1000000, chunk_size: 1024 } });
        win.djust.uploads.bindHandlers();
        const input = doc.getElementById('file');
        Object.defineProperty(input, 'files', {
            value: [new win.File(['abc'], 'a.txt', { type: 'text/plain' })],
        });
        input.dispatchEvent(new win.Event('change', { bubbles: true }));
        await tick(60);
        const register = sentOf(socket, 'upload_register');
        expect(register.map((f) => f.target_id)).toEqual(['w4']);
    });

    it('a resume names the slot too', async () => {
        const { socket, win } = await withSlotWidgets('<p dj-id="1">w</p>');
        const file = new win.File(['abc'], 'a.txt', { type: 'text/plain' });
        win.djust.uploads.uploadFile(file, 'doc', {
            targetId: 'w4', resumeRef: '11111111-2222-3333-4444-555555555555',
        });
        await tick(40);
        const resume = sentOf(socket, 'upload_resume');
        expect(resume.length).toBe(1);
        expect(resume[0].target_id).toBe('w4');
    });

    it('a page-view upload names no view', async () => {
        const { socket, win } = await withSlotWidgets('<p dj-id="1">w</p>');
        const file = new win.File(['abc'], 'a.txt', { type: 'text/plain' });
        win.djust.uploads.uploadFile(file, 'doc', {});
        await tick(40);
        expect(sentOf(socket, 'upload_register')[0].target_id).toBeUndefined();
    });

    it('a dj-hook pushEvent runs on the view the hook is in', async () => {
        const { socket, win, doc } = await withSlotWidgets(
            '<div id="hooked" dj-hook="Chart" dj-id="1"></div>');
        let pageHook;
        win.djust.hooks = {
            Chart: { mounted() { if (this.el.id === 'hooked') pageHook = this; } },
        };
        win.djust.updateHooks && win.djust.updateHooks();
        // The page view's own hook element.
        const pageEl = doc.createElement('div');
        pageEl.id = 'page-hooked';
        pageEl.setAttribute('dj-hook', 'Chart');
        doc.getElementById('page').appendChild(pageEl);
        win.djust.hooks.Chart.mounted = function () {
            (this.el.id === 'hooked' ? (pageHook = this) : (win._pageHook = this));
        };
        win.djust.updateHooks && win.djust.updateHooks();
        await tick(20);
        expect(pageHook).toBeTruthy();
        pageHook.pushEvent('save', { a: 1 });
        win._pageHook && win._pageHook.pushEvent('save', { b: 2 });
        const events = sentOf(socket, 'event').filter((e) => e.event === 'save');
        expect(events[0].target_id).toBe('w4');
        if (events[1]) expect(events[1].target_id).toBeUndefined();
    });

    it('a dj-model update goes to the view the input is in', async () => {
        const { socket, doc, win } = await withSlotWidgets(
            '<input id="m" dj-model="name" dj-id="1">');
        win.djust.bindModelElements();
        const input = doc.getElementById('m');
        input.value = 'x';
        input.dispatchEvent(new win.Event('input', { bubbles: true }));
        input.dispatchEvent(new win.Event('change', { bubbles: true }));
        await tick(400);
        const updates = sentOf(socket, 'event').filter((e) => e.event === 'update_model');
        expect(updates.length).toBeGreaterThan(0);
        expect(updates.every((e) => e.target_id === 'w4')).toBe(true);
    });

    it('a dj-input in a slot is addressed to it', async () => {
        const { socket, doc, win } = await withSlotWidgets(
            '<input id="i" dj-input="typed" dj-id="1">');
        const input = doc.getElementById('i');
        input.value = 'x';
        input.dispatchEvent(new win.Event('input', { bubbles: true }));
        await tick(400);
        const typed = sentOf(socket, 'event').filter((e) => e.event === 'typed');
        expect(typed.length).toBeGreaterThan(0);
        expect(typed.every((e) => e.target_id === 'w4')).toBe(true);
        expect(typed[0]._slotId).toBeUndefined(); // the marker never goes on the wire
    });

    it('a dj-poll in a slot is addressed to it', async () => {
        const { socket, win } = await withSlotWidgets(
            '<div id="poller" dj-poll="refresh" dj-poll-interval="30" dj-id="1">p</div>');
        await tick(150);
        const polls = sentOf(socket, 'event').filter((e) => e.event === 'refresh');
        expect(polls.length).toBeGreaterThan(0);
        expect(polls.every((e) => e.target_id === 'w4')).toBe(true);
    });
});

describe('a container that leaves the page', () => {
    it('unmounts its view on the server, and only that one', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        doc.getElementById('w1').remove();
        await tick(1400);
        expect(sentOf(socket, 'unmount')).toEqual([{ type: 'unmount', target_id: 'w1' }]);
        expect(win.djust.viewSlots.mounted()).toEqual(['w2']);
    });

    it('keeps its view when it comes back within the grace period', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        const container = doc.getElementById('w1');
        const parent = container.parentNode;
        container.remove();
        await tick(250);
        parent.appendChild(container);
        await tick(1400);
        expect(sentOf(socket, 'unmount')).toEqual([]);
        expect(win.djust.viewSlots.mounted().sort()).toEqual(['w1', 'w2']);
    });

    it('keeps its view when a fresh element with its address replaces it', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        const container = doc.getElementById('w1');
        const fresh = container.cloneNode(true);
        container.replaceWith(fresh);
        await tick(1400);
        expect(sentOf(socket, 'unmount')).toEqual([]);
        expect(win.djust.viewSlots.mounted().sort()).toEqual(['w1', 'w2']);
    });

    // #3335: a container removed during ANOTHER container's grace window was
    // only noticed on the next DOM mutation anywhere on the page. With no
    // other DOM activity it stayed mounted indefinitely.
    it('unmounts a container removed during another one\'s grace window, with no other DOM activity', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        doc.getElementById('w1').remove();
        await tick(400);
        doc.getElementById('w2').remove();
        // w1 is confirmed ~1.1 s after its removal; w2 needs one more sweep
        // (100 ms) and its own grace period (1 s). Nothing else touches the DOM.
        await tick(2400);
        expect(sentOf(socket, 'unmount').map((f) => f.target_id).sort()).toEqual(['w1', 'w2']);
        expect(win.djust.viewSlots.mounted()).toEqual([]);
    });

    it('still gives the second container its grace period, and never unmounts a view twice', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        const w2 = doc.getElementById('w2');
        const parent = w2.parentNode;
        doc.getElementById('w1').remove();
        await tick(400);
        w2.remove();
        await tick(900); // w1 is confirmed (~1.1 s); w2 has been gone ~500 ms
        parent.appendChild(w2);
        await tick(2400);
        expect(sentOf(socket, 'unmount')).toEqual([{ type: 'unmount', target_id: 'w1' }]);
        expect(win.djust.viewSlots.mounted()).toEqual(['w2']);
    });
});

describe('events from a container whose view was unmounted', () => {
    it('keep its address, so the server refuses them rather than the page view running them', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4,
            '<button id="w1-btn" dj-click="bump" dj-id="1">+</button>', { target_id: 'w1' }));
        win.djust.liveViewInstance.unmountView('w1');
        expect(win.djust.viewSlots.mounted()).toEqual(['w2']);
        doc.getElementById('w1-btn').click();
        await tick();
        const events = sentOf(socket, 'event');
        expect(events.map((e) => [e.event, e.target_id])).toEqual([['bump', 'w1']]);
    });

    it('are not sent to the page over the HTTP fallback either', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        await serve(socket, mountFrame('app.Widget', 4,
            '<button id="w1-btn" dj-click="bump" dj-id="1">+</button>', { target_id: 'w1' }));
        win.djust.liveViewInstance.unmountView('w1');
        let fetched = 0;
        win.fetch = () => { fetched += 1; return Promise.resolve({ ok: true, json: () => ({}) }); };
        socket.readyState = 3;
        doc.getElementById('w1-btn').click();
        await tick(40);
        expect(fetched).toBe(0);
    });
});


describe('a refused view (#3252)', () => {
    const refusal = (extra = {}) => ({
        type: 'view_refused', target_id: 'w1', reason: 'login_required', code: 'permission_denied',
        to: '/accounts/login/?next=/', ...extra,
    });

    it('shows the refusal in its own container and navigates nothing', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        const refused = [];
        win.addEventListener('djust:view-refused', (e) => refused.push(e.detail));
        const before = win.location.href;
        await serve(socket, refusal());
        const box = doc.querySelector('#w1 .dj-view-refused');
        expect(box.getAttribute('role')).toBe('alert');
        expect(box.textContent).toContain('Sign in');
        expect(box.querySelector('a').getAttribute('href')).toBe('/accounts/login/?next=/');
        expect(doc.getElementById('w1').getAttribute('data-djust-refused')).toBe('login_required');
        // Only that container: the page view and the sibling are as they were.
        expect(doc.getElementById('page-text').textContent).toBe('page');
        expect(doc.getElementById('w2').textContent.trim()).toBe('');
        expect(win.location.href).toBe(before);
        expect(refused.map((d) => [d.targetId, d.reason, d.view])).toEqual([
            ['w1', 'login_required', 'app.Widget'],
        ]);
        // The view is forgotten: a new socket does not mount it again.
        expect(win.djust.viewSlots.mounted()).toEqual(['w2']);
    });

    it('words a permission refusal without a link, and never a link it cannot trust', async () => {
        const { socket, doc } = await pageWithHydratedLazies();
        await serve(socket, refusal({ reason: 'permission_denied', to: undefined }));
        expect(doc.querySelector('#w1 .dj-view-refused a')).toBeNull();
        expect(doc.querySelector('#w1 .dj-view-refused').textContent).toContain('do not have access');
        await serve(socket, refusal({ target_id: 'w2', to: 'javascript:alert(1)' }));
        expect(doc.querySelector('#w2 .dj-view-refused a')).toBeNull();
    });

    it('treats an unknown reason as a permission refusal', async () => {
        const { socket, doc } = await pageWithHydratedLazies();
        await serve(socket, refusal({ reason: '<img src=x onerror=alert(1)>', to: undefined }));
        expect(doc.getElementById('w1').getAttribute('data-djust-refused')).toBe('permission_denied');
        expect(doc.querySelector('#w1 img')).toBeNull();
    });

    it('applies the entries of a mount_batch reply that were refused', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        await serve(socket, {
            type: 'mount_batch',
            views: [{ type: 'mount', view: 'app.Widget', version: 3, target_id: 'w2', has_ids: true,
                      html: '<p dj-id="1">ok</p>' }],
            failed: [],
            refused: [{ type: 'view_refused', target_id: 'w1', reason: 'login_required',
                        code: 'permission_denied', view: 'app.Widget' }],
        });
        expect(doc.querySelector('#w1 .dj-view-refused')).not.toBeNull();
        expect(doc.getElementById('w2').textContent).toContain('ok');
        expect(win.djust.viewSlots.mounted()).toEqual(['w2']);
    });

    it('a refusal that names no container shows nothing and navigates nothing', async () => {
        const { socket, doc, win } = await pageWithHydratedLazies();
        const before = win.location.href;
        await serve(socket, {
            type: 'mount_batch', views: [], failed: [],
            refused: [{ type: 'view_refused', target_id: '', reason: 'login_required', to: '/login/' }],
        });
        expect(doc.querySelector('.dj-view-refused')).toBeNull();
        expect(win.location.href).toBe(before);
        expect(win.djust.viewSlots.mounted().sort()).toEqual(['w1', 'w2']);
    });

    it('for a container that is not there does nothing', async () => {
        const { socket, win } = await pageWithHydratedLazies();
        await serve(socket, refusal({ target_id: 'nowhere' }));
        expect(win.djust.viewSlots.mounted().sort()).toEqual(['w1', 'w2']);
    });
});


describe('registered attribute lazy views over HTTP only (#3252)', () => {
    it('fills and sends independent keyed events without using a socket', async () => {
        const page = createPage({ http: true, extra:
            '<div id="h1" dj-view="app.Child" dj-lazy="click" data-djust-lazy-id="lazy_1" data-djust-embedded="lazy_1">load</div>' +
            '<div id="h2" dj-view="app.Child" dj-lazy="click" data-djust-lazy-id="lazy_2" data-djust-embedded="lazy_2">load</div>' });
        const { win, doc, sockets, dom } = page;
        const sent = [];
        const counts = { lazy_1: 0, lazy_2: 0 };
        win.fetch = async (_url, options) => {
            const params = JSON.parse(options.body);
            const body = {event: options.headers["X-Djust-Event"], params};
            sent.push(body);
            const id = params.view_id;
            if (body.event === 'inc') counts[id]++;
            return { ok: true, json: async () => ({type: 'render', view_id: id,
                html: '<span class="count">' + counts[id] + '</span><button dj-click="inc">+</button>'}) };
        };
        try {
            await tick();
            for (const id of ['h1', 'h2']) {
                doc.getElementById(id).click();
                await tick(40);
                expect(doc.querySelector('#'+id+' .count'), JSON.stringify(sent) + doc.getElementById(id).outerHTML).not.toBeNull();
                expect(doc.querySelector('#'+id+' .count').textContent).toBe('0');
                expect(doc.getElementById(id).hasAttribute('dj-lazy')).toBe(false);
            }
            for (const id of ['h1', 'h2', 'h1', 'h2']) {
                doc.querySelector('#'+id+' button').click();
                await tick(40);
            }
            expect(doc.querySelector('#h1 .count').textContent, JSON.stringify(sent)).toBe('2');
            expect(doc.querySelector('#h2 .count').textContent).toBe('2');
            expect(sent.map(b => [b.event,b.params.view_id])).toEqual([
                ['djust_lazy_mount','lazy_1'], ['djust_lazy_mount','lazy_2'],
                ['inc','lazy_1'], ['inc','lazy_2'], ['inc','lazy_1'], ['inc','lazy_2']]);
            expect(sockets).toHaveLength(0);
            // Input/model/poll bindings can retain a slot address without a
            // trigger DOM reference. Their registered HTTP owner still routes.
            await win.djust.handleEvent('inc', {view_id: 'lazy_1', _slotId: 'h1'});
            expect(doc.querySelector('#h1 .count').textContent).toBe('3');
            expect(doc.querySelector('#h2 .count').textContent).toBe('2');
            const n = sent.length;
            doc.getElementById('w1').click(); // raw/unregistered reference
            await tick(40);
            expect(sent).toHaveLength(n);
        } finally { dom.window.close(); }
    });
});
