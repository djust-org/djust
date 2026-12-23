/**
 * What a `@cache` hit does. An answer's patches are the difference between two
 * renders, so they are correct only on the render they were made for. They were
 * replayed on whatever the page showed, which added rows twice and left the
 * page out of step with the server. A hit now means "the page still shows this
 * answer": nothing is sent and nothing changes.
 */

import { describe, it, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'node:fs';

const client = readFileSync('./python/djust/static/djust/client.js', 'utf8');
const settle = () => new Promise(resolve => setTimeout(resolve, 0));

async function page() {
    const dom = new JSDOM(`<!doctype html><html><body><div dj-view="app.Search" dj-root dj-id="0">` +
        `<ul dj-id="1"><li dj-id="a">apple</li></ul><button id="go" dj-id="2">go</button></div></body></html>`,
    { url: 'http://localhost/', runScripts: 'dangerously' });
    const { window } = dom;
    const sent = [];
    window.WebSocket = class {
        static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
        constructor() { this.readyState = 1; }
        send(data) { sent.push(JSON.parse(data)); }
        close() {}
    };
    window.CSS = window.CSS || {};
    window.CSS.escape = window.CSS.escape || (value => String(value));
    window.eval(client);
    await new Promise(resolve => setTimeout(resolve, 20));
    const ws = window.djust.liveViewInstance;
    await ws.handleMessage({
        type: 'mount', view: 'app.Search', version: 1, protocol: window.djust.PROTOCOL,
        cache_config: { search: { ttl: 60, key_params: ['value'] } },
    });
    const button = window.document.getElementById('go');
    let version = 1;
    const events = () => sent.filter(frame => frame.type === 'event');
    return {
        window, ws, events,
        rows: () => [...window.document.querySelectorAll('li')].map(li => li.textContent),
        search: value => window.djust.handleEvent('search', { _targetElement: button, value }),
        other: () => window.djust.handleEvent('other', { _targetElement: button }),
        reply: async (patches, extra = {}) => {
            const { ref, params } = events().pop();
            version += 1;
            await ws.handleMessage({
                type: 'render', ref, version, patches, cache_request_id: params._cacheRequestId, ...extra,
            });
            await settle();
        },
        push: async patches => {
            version += 1;
            await ws.handleMessage({ type: 'render', source: 'push', version, patches });
            await settle();
        },
    };
}

const add = (id, text, index) => ({
    type: 'InsertChild', path: [0], d: '1', index,
    node: { tag: 'li', attrs: { 'dj-id': id }, children: [{ tag: '#text', text }] },
});

describe('@cache', () => {
    it('a repeat while the page still shows the answer sends nothing and changes nothing', async () => {
        const p = await page();
        p.search('b');
        await p.reply([add('b', 'banana', 1)]);
        expect(p.rows()).toEqual(['apple', 'banana']);
        await p.search('b');
        expect(p.events()).toHaveLength(1);
        expect(p.rows()).toEqual(['apple', 'banana']);
        expect(p.window.djust._getEventSeqState().pendingEventRefs).toEqual([]);
    });

    it('a repeat after another answer changed the page asks the server', async () => {
        const p = await page();
        p.search('b');
        await p.reply([add('b', 'banana', 1)]);
        p.search('c');
        await p.reply([add('c', 'cherry', 2)]);
        p.search('b');
        await settle();
        expect(p.events().map(e => e.params.value)).toEqual(['b', 'c', 'b']);
        expect(p.rows()).toEqual(['apple', 'banana', 'cherry']);
    });

    it('a repeat after a server push changed the page asks the server', async () => {
        const p = await page();
        p.search('b');
        await p.reply([add('b', 'banana', 1)]);
        await p.push([add('c', 'cherry', 2)]);
        p.search('b');
        await settle();
        expect(p.events()).toHaveLength(2);
    });

    it('a repeat while another event is unanswered asks the server', async () => {
        const p = await page();
        p.search('b');
        await p.reply([add('b', 'banana', 1)]);
        p.other();
        p.search('b');
        await settle();
        expect(p.events().map(e => e.event)).toEqual(['search', 'other', 'search']);
    });

    it('an answer whose background work is still running is not reused', async () => {
        const p = await page();
        p.search('b');
        await p.reply([add('b', 'banana', 1)], { async_pending: true, async_batch: 'b1' });
        p.search('b');
        await settle();
        expect(p.events()).toHaveLength(2);
    });
});
