/**
 * The component scripts that take a server push, follow the connection or ask
 * the view for something, against the REAL client.js: a push arrives as a
 * `render` frame's effect, the connection drops at the socket, and what the
 * view is asked is read from the frames the client sends. Dispatching the
 * event a script listens for by hand would pass whatever the client does.
 */

import { describe, it, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';
import { openContracts } from './_open_contracts.js';

const DIR = './python/djust/components/static/djust_components/';
// eslint-disable-next-line security/detect-non-literal-fs-filename -- fixed names
const read = (f) => fs.readFileSync(f, 'utf-8');
const client = read('./python/djust/static/djust/client.js');
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** A mounted page with `scripts` loaded; `socket` is the client's own. */
async function mounted(markup, scripts) {
    const html = `<div dj-view="a.V" dj-root dj-id="0">${markup}</div>`;
    const block = openContracts(html);
    const { contracts } = JSON.parse(block.replace(/<[^>]+>/g, ''));
    const dom = new JSDOM(
        `<!DOCTYPE html><html><body>${html}${block}</body></html>`,
        { url: 'http://localhost/', runScripts: 'dangerously', pretendToBeVisual: true },
    );
    const { window } = dom;
    const document = window.document;
    const sockets = [];
    window.WebSocket = class {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor() { this.readyState = 0; this.sent = []; this.bufferedAmount = 0; sockets.push(this); }
        send(m) { this.sent.push(JSON.parse(m)); }
        close() { this.readyState = 3; }
        open() { this.readyState = 1; this.onopen({}); }
        receive(frame) { this.onmessage({ data: JSON.stringify(frame) }); }
        drop() { this.readyState = 3; this.onclose({ code: 1006 }); }
    };
    const watched = [];
    window.IntersectionObserver = class {
        constructor(callback) { this.callback = callback; this.targets = new Set(); watched.push(this); }
        observe(el) { this.targets.add(el); }
        unobserve(el) { this.targets.delete(el); }
        disconnect() { this.targets.clear(); }
    };
    window.console.error = () => {};
    window.console.warn = () => {};
    window.eval(client);
    for (const script of scripts) window.eval(read(DIR + script));
    if (document.readyState === 'loading') {
        await new Promise((resolve) => document.addEventListener('DOMContentLoaded', resolve));
    }
    await sleep(10);
    const connect = async (socket) => {
        socket.open();
        socket.receive({ type: 'connect', session_id: 's', protocol: window.djust.PROTOCOL });
        socket.receive({ type: 'mount', session_id: 's', view: 'a.V', version: 1, has_ids: true, parameter_contracts: contracts });
        await sleep(20);
    };
    await connect(sockets[0]);
    return {
        window, document, sockets, connect,
        $: (sel) => document.querySelector(sel),
        socket: sockets[0],
        events: () => sockets[0].sent.filter((m) => m.type === 'event').map((m) => [m.event, m.params]),
        push: async (event, payload) => {
            sockets[0].receive({ type: 'render', version: 2, patches: [], effects: [{ kind: 'push_event', event, payload }] });
            await sleep(20);
        },
        /** The browser reports whether each watched element matching `sel` is in view. */
        see: async (sel, isIntersecting = true) => {
            for (const observer of watched) {
                for (const target of observer.targets) {
                    if (target.matches(sel)) observer.callback([{ isIntersecting, target }]);
                }
            }
            await sleep(20);
        },
        watching: () => watched.flatMap((o) => [...o.targets]),
    };
}

describe('server pushes reach the components', () => {
    const TOASTS = '<div class="dj-toast-container dj-toast-container--top-right" data-max-toasts="2"></div>';

    it('push_toast() shows a toast, once even when the script is loaded twice', async () => {
        const page = await mounted(TOASTS, ['toast-container.js', 'toast-container.js']);
        await page.push('__toast__', { message: 'Saved!', type: 'success', duration: 0 });
        const toasts = page.document.querySelectorAll('.dj-server-toast');
        expect(toasts.length).toBe(1);
        expect(toasts[0].className).toContain('dj-server-toast--success');
        expect(toasts[0].querySelector('.dj-server-toast__message').textContent).toBe('Saved!');
        await page.push('__toast__', { message: '2', duration: 0 });
        await page.push('__toast__', { message: '3', duration: 0 });
        expect([...page.document.querySelectorAll('.dj-server-toast__message')].map((m) => m.textContent))
            .toEqual(['2', '3']);
    });

    it("leaves {% toast_container %} (toasts the server renders) and other pushes alone", async () => {
        const page = await mounted(TOASTS + '<div id="own" class="dj-toast-container"></div>', ['toast-container.js']);
        await page.push('other', { message: 'no' });
        expect(page.$('.dj-server-toast')).toBe(null);
        await page.push('__toast__', { message: 'yes' });
        expect(page.$('#own').children.length).toBe(0);
    });

    it('streaming_text appends the chunks of its own stream_event', async () => {
        const text = (id, event) => `<div id="${id}" class="dj-streaming-text" data-stream-event="${event}">` +
            '<div class="dj-streaming-text__content"></div></div>';
        const page = await mounted(text('a', 'tok') + text('b', 'other'), ['streaming-text.js']);
        await page.push('tok', { chunk: 'Hel' });
        await page.push('tok', { text: 'lo' });
        expect([page.$('#a').textContent, page.$('#b').textContent]).toEqual(['Hello', '']);
        await page.push('tok', { replace: '' });
        expect(page.$('#a').textContent).toBe('');
    });

    it('live_counter shows the pushed value, zero included', async () => {
        const page = await mounted(
            '<div class="dj-live-counter" data-stream-event="cnt"><span class="dj-live-counter__value" data-value="5">5</span></div>',
            ['live-counter.js'],
        );
        const value = page.$('.dj-live-counter__value');
        await page.push('cnt', { value: 7 });
        expect(value.textContent).toBe('7');
        await page.push('cnt', { value: 0 });
        expect([value.textContent, value.dataset.value]).toEqual(['0', '0']);
        await page.push('cnt', {});
        expect(value.textContent).toBe('0');
    });
});

describe('connection_status', () => {
    it('shows while the socket is down and flashes when it is back', async () => {
        const page = await mounted(
            '<div class="dj-connection-status" data-reconnecting-text="Re…" data-connected-text="Back" hidden>' +
            '<span class="dj-connection-status__text"></span></div>',
            ['connection-status.js'],
        );
        const bar = page.$('.dj-connection-status');
        expect(bar.hidden).toBe(true);
        page.socket.drop();
        await sleep(20);
        expect([bar.hidden, bar.textContent]).toEqual([false, 'Re…']);
        for (let i = 0; i < 300 && page.sockets.length < 2; i++) await sleep(20);
        await page.connect(page.sockets[1]);
        expect([bar.hidden, bar.textContent]).toEqual([false, 'Back']);
        expect(bar.classList.contains('dj-connection-status--reconnecting')).toBe(false);
    }, 15000);
});

describe('infinite_scroll', () => {
    const items = (n) => Array.from({ length: n }, (_, i) => `<p>${i}</p>`).join('');
    const LIST = '<div id="list" class="dj-infinite-scroll" dj-hook="InfiniteScroll" data-event="load_more" ' +
        `data-threshold="200px"><div class="dj-infinite-scroll__content">${items(3)}</div></div>`;
    const names = (page) => page.events().map(([name]) => name);

    it('asks the view for more when the last item comes into view', async () => {
        const page = await mounted(LIST, ['infinite-scroll.js']);
        expect(page.watching().map((el) => el.textContent)).toEqual(['2']);
        await page.see('p', false);
        expect(names(page)).toEqual([]);
        await page.see('p');
        expect(names(page)).toEqual(['load_more']);
    });

    it('asks again once the list has grown, and not for a render that added nothing', async () => {
        const page = await mounted(LIST, ['infinite-scroll.js']);
        await page.see('p');
        const content = page.$('.dj-infinite-scroll__content');
        page.$('#list').classList.add('x'); // an unrelated patch
        await sleep(20);
        expect(page.watching().map((el) => el.textContent)).toEqual(['2']);
        content.insertAdjacentHTML('beforeend', '<p>3</p><p>4</p>');
        await sleep(20);
        expect(page.watching().map((el) => el.textContent)).toEqual(['4']);
        await page.see('p');
        expect(names(page)).toEqual(['load_more', 'load_more']);
        content.lastElementChild.replaceWith(content.lastElementChild.cloneNode(true)); // same length
        await sleep(20);
        await page.see('p');
        expect(names(page)).toEqual(['load_more', 'load_more']);
    });

    it('waits while loading, asks when that ends, and stops when finished', async () => {
        const page = await mounted(LIST.replace('"dj-infinite-scroll"', '"dj-infinite-scroll dj-infinite-scroll--loading"'), ['infinite-scroll.js']);
        await page.see('p');
        expect(names(page)).toEqual([]);
        page.$('#list').className = 'dj-infinite-scroll';
        await sleep(20);
        await page.see('p');
        expect(names(page)).toEqual(['load_more']);
        page.$('#list').className = 'dj-infinite-scroll dj-infinite-scroll--finished';
        page.$('.dj-infinite-scroll__content').insertAdjacentHTML('beforeend', '<p>3</p>');
        await sleep(20);
        await page.see('p');
        expect(names(page)).toEqual(['load_more']);
    });

    it('the InfiniteScroll component (no items of its own) is its own end marker', async () => {
        const page = await mounted(
            '<div id="end" class="dj-infinite-scroll" dj-hook="InfiniteScroll" data-event="more"></div>', ['infinite-scroll.js']);
        await page.see('#end');
        expect(names(page)).toEqual(['more']);
    });
});

describe('countdown', () => {
    const timer = (ms) => '<div dj-hook="Countdown" data-event="timer_done" ' +
        `data-target="${new Date(Date.now() + ms).toISOString()}"><span data-unit="seconds"></span></div>`;

    it('sends its event when it reaches zero, once', async () => {
        const page = await mounted(timer(1500), ['countdown.js']);
        expect(page.events()).toEqual([]);
        await sleep(3300);
        expect(page.events().map(([name, params]) => [name, params.finished])).toEqual([['timer_done', true]]);
    }, 10000);

    it('one that was over before the page loaded sends nothing', async () => {
        const page = await mounted(timer(-60000), ['countdown.js']);
        await sleep(30);
        expect(page.events()).toEqual([]);
    });
});
