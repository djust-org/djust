/**
 * Client bugs found in the December 2026 code review, one block per bug.
 */

import { describe, it, expect, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const read = (path) => fs.readFileSync(`./python/djust/${path}`, 'utf-8');
const CLIENT = read('static/djust/client.js');
const DATA_TABLE = read('components/static/djust_components/data-table.js');
const THEME_COMPONENTS = read('theming/static/djust_theming/js/components.js');

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** The real client on a page. `http` keeps it off the socket. */
function page(body, { http = true, url = 'http://localhost/shop/', view = 'app.Shop', before } = {}) {
    const root = view ? `<div dj-root dj-view="${view}" id="page">${body}</div>` : body;
    const dom = new JSDOM(`<!DOCTYPE html><html><body>${root}</body></html>`, {
        url, runScripts: 'dangerously', pretendToBeVisual: true,
    });
    const { window } = dom;
    window.console = { log() {}, error() {}, warn() {}, debug() {}, info() {} };
    window.CSS = window.CSS || {};
    window.CSS.escape = window.CSS.escape || ((v) => String(v).replace(/([^\w-])/g, '\\$1'));
    window.scrollTo = () => {};
    window.Element.prototype.scrollIntoView = function (options) {
        (window.scrolled = window.scrolled || []).push([this.id, options]);
    };
    const sockets = [];
    window.WebSocket = class {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor() {
            this.readyState = 0;
            this.sent = [];
            this.closed = 0;
            sockets.push(this);
        }
        send(data) { this.sent.push(JSON.parse(data)); }
        close() { this.closed += 1; this.readyState = 3; }
        open() { this.readyState = 1; this.onopen({}); }
    };
    if (http) window.DJUST_USE_WEBSOCKET = false;
    const events = [];
    window.fetch = vi.fn(async (_url, options = {}) => {
        const headers = options.headers || {};
        events.push({ name: headers['X-Djust-Event'], body: JSON.parse(options.body || '{}') });
        return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({}), text: async () => '{}' };
    });
    if (before) before(window);
    window.eval(CLIENT);
    if (!window.djustInitialized) window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return { dom, window, document: window.document, sockets, events };
}

const input = (window, el, value) => {
    el.value = value;
    el.dispatchEvent(new window.Event('input', { bubbles: true }));
};

describe('socket discarded while it was connecting', () => {
    it('closes when it opens and leaves the page alone', () => {
        const { window, document, sockets } = page('', { http: false });
        const [socket] = sockets;
        window.djust.liveViewInstance.disconnect();
        socket.open();
        expect(socket.closed).toBe(1);
        expect(document.body.classList.contains('dj-connected')).toBe(false);
    });
});

describe('debounced dj-click on a link', () => {
    it('does not follow the link while the click waits', () => {
        const { window, document } = page('<a id="a" href="/away/" dj-click="go" dj-debounce="200">x</a>');
        const click = new window.MouseEvent('click', { bubbles: true, cancelable: true });
        document.getElementById('a').dispatchEvent(click);
        expect(click.defaultPrevented).toBe(true);
    });
});

describe('dj-copy feedback', () => {
    const open = () => {
        const env = page('<button id="b" dj-copy="text"><svg id="icon"></svg> Copy</button>', {
            before: (window) => { window.navigator.clipboard = { writeText: async () => {} }; },
        });
        env.button = env.document.getElementById('b');
        env.icon = env.document.getElementById('icon');
        return env;
    };

    it('puts the same nodes back, also after a second click', async () => {
        const { button, icon } = open();
        button.click();
        await wait(20);
        expect(button.textContent).toBe('Copied!');
        button.click();
        await wait(1600);
        expect(button.textContent).toBe(' Copy');
        expect(button.firstChild).toBe(icon);
    });

    it('keeps content the server rendered meanwhile', async () => {
        const { button } = open();
        button.click();
        await wait(20);
        button.textContent = 'Copy again';
        await wait(1600);
        expect(button.textContent).toBe('Copy again');
    });
});

describe('lazy views', () => {
    const LAZY = '<div id="lazy" dj-view="app.Chart" dj-lazy="click"></div>';
    const mounted = (socket) => socket.sent.filter((m) => m.type === 'mount' && m.view === 'app.Chart');

    it('a view queued during a failed connection mounts on the next one', () => {
        const { window, document, sockets } = page(LAZY, { http: false, view: null });
        document.getElementById('lazy').click();
        expect(sockets).toHaveLength(1);
        sockets[0].readyState = 3;
        window.djust.liveViewInstance.connect();
        sockets[1].open();
        expect(mounted(sockets[1])).toHaveLength(1);
    });

    it('a view inserted by an update is registered', () => {
        const { window, document } = page('<p></p>');
        const holder = document.createElement('div');
        holder.innerHTML = LAZY;
        document.getElementById('page').appendChild(holder);
        window.djust.reinitAfterDOMUpdate(document.getElementById('page'));
        expect(document.getElementById('lazy').classList.contains('djust-lazy-click')).toBe(true);
    });
});

describe('navigation', () => {
    const connect = (window) => {
        const sent = [];
        const live = window.djust.liveViewInstance;
        live.ws = { readyState: 1, send() {}, close() {} };
        live.viewMounted = true;
        live.sendMessage = (message) => sent.push(message);
        live.liveRedirectMount = (message) => sent.push(message);
        return sent;
    };
    const open = (body, options) => {
        const env = page(body, { http: false, ...options });
        env.window.djust._routeMap = { '/shop/': 'app.Shop', '/cart/': 'app.Cart' };
        env.sent = connect(env.window);
        return env;
    };
    const autoClick = (env, id) => {
        const event = new env.window.MouseEvent('click', { bubbles: true, cancelable: true });
        Object.defineProperty(event, 'target', { value: env.document.getElementById(id) });
        env.window.djust.navigation._handleAutoNavigateClick(event);
        return event;
    };

    it('keeps the anchor of a link and scrolls to it', () => {
        const env = open('<a id="same" href="/shop/?p=2#row">x</a><i id="row"></i>');
        autoClick(env, 'same');
        expect(env.window.location.href).toBe('http://localhost/shop/?p=2#row');
        expect(env.window.scrolled.map(([id]) => id)).toEqual(['row']);
    });

    it('scrolls to the anchor of another view once that view is in the page', () => {
        const env = open('<a id="other" href="/cart/#total">x</a>');
        autoClick(env, 'other');
        expect(env.window.location.hash).toBe('#total');
        expect(env.window.scrolled).toBeUndefined();
        env.document.getElementById('page').innerHTML = '<i id="total"></i>';
        env.window.djust.navigation.scrollToPendingHash();
        expect(env.window.scrolled.map(([id]) => id)).toEqual(['total']);
    });

    it('leaves a link to an ordinary page to the browser', () => {
        const env = open('<a id="admin" href="/admin/">x</a>');
        expect(autoClick(env, 'admin').defaultPrevented).toBe(false);
    });

    it('dj-patch and live_patch keep every value of a repeated key', () => {
        const env = open('<a id="p" dj-patch="?tag=a&tag=b">x</a>', { url: 'http://localhost/shop/?tag=z&q=1' });
        env.window.djust.navigation.bindDirectives();
        env.document.getElementById('p').click();
        expect(env.window.location.search).toBe('?q=1&tag=a&tag=b');
        expect(env.sent.at(-1).params).toEqual({ q: '1', tag: ['a', 'b'] });
        env.window.djust.navigation.handleNavigation({
            action: 'live_patch', params: { tag: ['c', 'd'], empty: '' },
        });
        expect(env.window.location.search).toBe('?tag=c&tag=d');
    });
});

describe('Back with nothing mounted to answer it', () => {
    const reloads = (to) => {
        const { dom, window } = page('');
        let count = 0;
        dom.virtualConsole.on('jsdomError', (error) => { count += /navigation/.test(error.message) ? 1 : 0; });
        window.history.replaceState({ djust: true }, '', to);
        window.dispatchEvent(new window.PopStateEvent('popstate', { state: { djust: true } }));
        return count;
    };

    it('loads the page the address bar names, but not for an anchor', () => {
        expect(reloads('/shop/?p=1')).toBe(1);
        expect(reloads('/shop/#row')).toBe(0);
    });
});

describe('service-worker lookups without the feature', () => {
    it('answer at once', async () => {
        const posted = [];
        const { window } = page('', {
            before: (w) => Object.defineProperty(w.navigator, 'serviceWorker', {
                value: { controller: { postMessage: (m) => posted.push(m) }, addEventListener() {} },
            }),
        });
        const started = Date.now();
        expect((await window.djust._sw.lookupVdom('/a')).hit).toBe(false);
        expect((await window.djust._sw.lookupState('/a')).hit).toBe(false);
        expect(Date.now() - started).toBeLessThan(200);
        expect(posted.filter((m) => /LOOKUP/.test(m.type))).toEqual([]);
    });
});

describe('dj-loading.show', () => {
    it('is hidden again when an update drops its inline style', () => {
        const { window, document } = page('<b id="s" dj-loading.show dj-loading.for="save" style="display:none"></b>');
        const spinner = document.getElementById('s');
        window.djust.globalLoadingManager.scanAndRegister();
        spinner.removeAttribute('style');
        window.djust.globalLoadingManager.scanAndRegister();
        expect(spinner.style.display).toBe('none');
    });
});

describe('debounced dj-model', () => {
    const open = () => page(
        '<input id="a" dj-model.debounce-300="first"><input id="b" dj-model.debounce-300="second">'
        + '<button id="save" dj-click="save"></button>',
    );

    it('reaches the server before the click that follows it', async () => {
        const { window, document, events } = open();
        input(window, document.getElementById('a'), 'one');
        document.getElementById('save').click();
        await wait(50);
        expect(events.map((e) => e.name)).toEqual(['update_model', 'save']);
        expect(events[0].body).toMatchObject({ field: 'first', value: 'one' });
        await wait(350);
        expect(events).toHaveLength(2);
    });

    it('every field is sent when the page is left', async () => {
        const { window, document, events } = open();
        input(window, document.getElementById('a'), 'one');
        input(window, document.getElementById('b'), 'two');
        window.dispatchEvent(new window.Event('pagehide'));
        await wait(20);
        expect(events.map((e) => e.body.value)).toEqual(['one', 'two']);
    });
});

describe('@debounce handler shared by two controls', () => {
    it('sends the first control\'s edit when the second one calls', async () => {
        const { window, document, events } = page(
            '<input id="a" name="a" dj-change="autosave" dj-value-row="1"><input id="b" name="b" dj-change="autosave" dj-value-row="2">',
        );
        window.djust.setHandlerConfig({ autosave: { debounce: { wait: 0.1 } } });
        const change = (id, value) => {
            const el = document.getElementById(id);
            el.value = value;
            el.dispatchEvent(new window.Event('change', { bubbles: true }));
        };
        change('a', '1');
        change('a', '2');
        change('b', '3');
        await wait(200);
        expect(events.map((e) => e.body.row)).toEqual(['1', '2']);
    });
});

describe('virtual list', () => {
    const open = (attrs) => {
        const rows = Array.from({ length: 50 }, (_, i) => `<div><input id="i${i}"></div>`).join('');
        const env = page(`<div id="list" dj-virtual="rows" ${attrs} dj-virtual-overscan="2">${rows}</div>`, { before: (window) => {
            Object.defineProperty(window.HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 100 });
            window.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
        } });
        env.window.djust.initVirtualLists(env.document);
        return env;
    };

    it.each([
        ['fixed', 'dj-virtual-item-height="20"'],
        ['variable', 'dj-virtual-variable-height dj-virtual-estimated-height="20"'],
    ])('keeps the focus of a row that stays in view (%s height)', async (_name, attrs) => {
        const { window, document } = open(attrs);
        const list = document.getElementById('list');
        document.getElementById('i4').focus();
        list.scrollTop = 40;
        list.dispatchEvent(new window.Event('scroll'));
        await wait(60);
        expect(document.getElementById('i8')).not.toBeNull();
        expect(document.activeElement.id).toBe('i4');
        const shown = Array.from(list.querySelectorAll('input'), (el) => Number(el.id.slice(1)));
        expect(shown).toEqual(shown.slice().sort((a, b) => a - b));
    });

    it('a list that left the page is no longer tracked', () => {
        const { window, document } = open('dj-virtual-item-height="20"');
        expect(window.djust._virtualListsTracked()).toBe(1);
        document.getElementById('list').remove();
        window.djust.initVirtualLists(document);
        expect(window.djust._virtualListsTracked()).toBe(0);
    });
});

describe('infinite scroll', () => {
    it('a single row loads the next page', () => {
        const observed = [];
        const { window, document } = page('<div id="feed" dj-viewport-bottom="more"><p id="only"></p></div>', { before: (w) => {
            w.IntersectionObserver = class {
                observe(el) { observed.push(el.id); }
                unobserve() {}
                disconnect() {}
            };
        } });
        window.djust.initInfiniteScroll(document);
        expect(observed).toContain('only');
    });
});

describe('tour bubble', () => {
    it('scrolls at once, so it is placed where the target ends up', () => {
        const { window, document } = page(
            '<div id="dj-tutorial-bubble" class="dj-tutorial-bubble" data-event="tour:narrate"></div><b id="t"></b>',
        );
        document.dispatchEvent(new window.CustomEvent('tour:narrate', { detail: { text: 'Hi', target: '#t' } }));
        expect(window.scrolled).toEqual([['t', { behavior: 'instant', block: 'center' }]]);
    });
});

describe('dj-sticky-scroll', () => {
    it('follows text that grows in place', async () => {
        const { document } = page('<div id="log" dj-sticky-scroll><p id="line">a</p></div>');
        const log = document.getElementById('log');
        await wait(10);
        Object.defineProperty(log, 'scrollHeight', { configurable: true, value: 500 });
        document.getElementById('line').firstChild.data = 'a b';
        await wait(10);
        expect(log.scrollTop).toBe(500);
    });
});

describe('data table keys', () => {
    it('leave a field being edited in a cell alone', () => {
        const dom = new JSDOM(
            '<div class="data-table-wrapper" data-keyboard-nav="true"><table class="data-table"><tbody>'
            + '<tr><td><input id="f" value="abc"></td><td id="next">x</td></tr></tbody></table></div>',
            { runScripts: 'dangerously', url: 'http://localhost/' },
        );
        const { window } = dom;
        window.eval(DATA_TABLE);
        const field = window.document.getElementById('f');
        const wrapper = window.document.querySelector('.data-table-wrapper');
        window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
        expect(wrapper._dtKeyboard).toBe(true);
        field.focus();
        const key = new window.KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true });
        field.dispatchEvent(key);
        expect(key.defaultPrevented).toBe(false);
        expect(window.document.activeElement).toBe(field);
    });
});

describe('theme components on a LiveView page', () => {
    const escape = (view) => {
        const dom = new JSDOM(`<main ${view}><div id="m" data-theme-modal></div></main>`, {
            runScripts: 'dangerously', url: 'http://localhost/',
        });
        dom.window.eval(THEME_COMPONENTS);
        const { document, KeyboardEvent } = dom.window;
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
        return document.getElementById('m').hidden;
    };

    it('leave a modal to the server, and still close it on a plain page', () => {
        expect(escape('dj-view="app.Shop"')).toBe(false);
        expect(escape('')).toBe(true);
    });
});

describe('{% if %} content beside an unkeyed insert', () => {
    // Recorded from the server for
    // {% for e in l %}<p>{{ e }}</p>{% endfor %}<div>{% if a %}<b>SHOWN</b>{% endif %}</div><div>two</div>
    // with l going from [] to ['x']: the first div is replaced by the <p>, the
    // second becomes the one with the {% if %}.
    const element = (tag, id, text) => ({
        tag, attrs: { 'dj-id': id }, text: null, key: null, djust_id: id,
        children: [{ tag: '#text', attrs: {}, children: [], text, key: null }],
    });
    const IF = '<!--dj-if id="if-9-0"--><b dj-id="7">SHOWN</b><!--/dj-if-->';
    const PATCHES = [
        { type: 'Replace', path: [0], d: '1', node: element('p', '5', 'x') },
        { type: 'InsertSubtree', id: 'if-9-0', path: [1], d: '3', index: 0, html: IF },
        { type: 'RemoveChild', path: [1], d: '3', index: 0 },
        { type: 'InsertChild', path: [], d: '0', index: 2, node: element('div', '8', 'two') },
    ];

    it('stays on the page', () => {
        const { window, document } = page(
            `<div dj-id="1">${IF.replace('"7"', '"2"')}</div><div dj-id="3">two</div>`,
        );
        const root = document.getElementById('page');
        root.setAttribute('dj-id', '0');
        window.djust.applyPatches(PATCHES);
        expect(Array.from(root.children, (el) => el.textContent)).toEqual(['x', 'SHOWN', 'two']);
        // Applied again, the block is there already.
        window.djust._applyPatchBatch([PATCHES[1]], root);
        expect(root.querySelectorAll('b')).toHaveLength(1);
    });
});
