/**
 * The browser half of the offline queue (#4531): which events wait, what is
 * sent when the connection is back, and what each answer does.
 *
 * jsdom has no IndexedDB, so the queue keeps its changes in memory here; the
 * stored queue is covered by tests/playwright/test_offline_queue_4531.py.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const CLIENT_JS = fs.readFileSync('python/djust/static/djust/client.js', 'utf-8');
const config = (extra = {}) => JSON.stringify({
    events: ['like', 'note'], user: 'ann', version: 1, max_age: 1000, ...extra,
}).replace(/"/g, '&quot;');

const open = [];
afterEach(() => open.splice(0).forEach((dom) => dom.window.close()));

/** A page whose socket is `sent`: each event it gets is answered by `answer`. */
function page({ attr = config(), answer = () => ({ status: 'applied' }), body = '' } = {}) {
    const dom = new JSDOM(`<!DOCTYPE html><body><div dj-root>
        <div id="q" dj-offline-queue="${attr}" data-dj-local='{"liked": false}'>
            <button id="like" data-dj-local-bind='{"aria-pressed": "liked"}' aria-pressed="false"></button>
            <span data-dj-offline-queue-count>0</span>
        </div><button id="outside"></button>${body}</div></body>`,
    { url: 'http://localhost/board/?p=1', runScripts: 'dangerously' });
    open.push(dom);
    const { window } = dom;
    window.DJUST_USE_WEBSOCKET = false;
    let online = false;
    Object.defineProperty(window.navigator, 'onLine', { get: () => online });
    window.eval(CLIENT_JS);
    const { djust } = window;
    djust._localBindings.sync(window.document);

    const sent = [];
    const events = [];
    for (const name of ['queued', 'synced', 'conflict']) {
        window.addEventListener('djust:offline-' + name, (e) => events.push([name, e.detail]));
    }
    window.fetch = vi.fn(async (_url, init) => {
        const body = JSON.parse(init.body);
        sent.push({ event: init.headers['X-Djust-Event'], ...body });
        const reply = answer(body, sent.length);
        if (reply.name === 'TypeError') throw reply;
        if (reply.http) return { ok: false, status: reply.http, headers: new Map(), json: async () => reply.body };
        return {
            ok: true, status: 200, headers: new Map(),
            json: async () => ({ type: 'render', effects: [{
                kind: 'push_event', event: 'djust:offline-result',
                payload: { id: body._offline?.id, ...reply },
            }] }),
        };
    });
    const el = (id) => window.document.getElementById(id);
    const tick = () => new Promise((r) => setTimeout(r, 5));
    return {
        window, djust, sent, events, el,
        setOnline: (value) => { online = value; },
        act: async (event, params = {}, id = 'like') => {
            await djust.handleEvent(event, { ...params, _targetElement: el(id) });
            await tick();
        },
        back: async () => { online = true; await djust.offlineQueue.flush(); await tick(); },
    };
}

describe('offline queue (#4531)', () => {
    it('keeps an event made offline and sends it, by its own name and in order, when back', async () => {
        const p = page();
        await p.act('like', { item: 42 });
        await p.act('note', { _args: ['hello'] });
        expect(p.sent).toEqual([]);
        expect(p.window.document.body.dataset.djOfflinePending).toBe('2');
        expect(p.window.document.querySelector('[data-dj-offline-queue-count]').textContent).toBe('2');

        await p.back();
        expect(p.sent.map((s) => s.event)).toEqual(['like', 'note']);
        expect(p.sent[0]).toMatchObject({ item: 42, _offline: { user: 'ann', base: 1 } });
        expect(p.sent[1]._args).toEqual(['hello']);
        expect(p.events.map(([n]) => n)).toEqual(['queued', 'queued', 'synced', 'synced']);
        expect(p.window.document.body.dataset.djOfflinePending).toBeUndefined();
    });

    it('queues only what the server listed, inside the marked element', async () => {
        const p = page();
        await p.act('delete');
        await p.act('like', {}, 'outside');
        await p.act('like', { component_id: 'c1' });
        expect(await p.djust.offlineQueue.pending()).toEqual([]);
        expect(p.sent.map((s) => s.event)).toEqual(['delete', 'like', 'like']);
    });

    it('holds the optimistic display until the answer, and undoes it on a refusal', async () => {
        const p = page({ answer: () => ({ status: 'rejected', reason: 'version_mismatch', message: 'Too late' }) });
        const params = { _targetElement: p.el('like') };
        const guess = p.djust._localBindings.write(p.el('like'), { key: 'liked', optimistic: true }, true);
        p.djust._localBindings.claim(params, [guess]);
        await p.djust.handleEvent('like', params);
        expect(p.el('like').getAttribute('aria-pressed')).toBe('true');
        await p.back();
        expect(p.el('like').getAttribute('aria-pressed')).toBe('false');
        expect(p.events.at(-1)).toMatchObject(['conflict', { event: 'like', reason: 'version_mismatch', message: 'Too late', pending: 0 }]);
    });

    it('sends the second change with the version the first one produced', async () => {
        const p = page({ answer: (_b, n) => ({ status: 'applied', version: 1 + n }) });
        await p.act('like');
        await p.act('like');
        await p.back();
        expect(p.sent.map((s) => s._offline.base)).toEqual([1, 2]);
    });

    it('goes on after a change the server refuses outright', async () => {
        const p = page({
            answer: (b) => (b.item === 1
                ? { http: 403, body: { error: 'Permission denied', code: 'permission_denied' } }
                : { status: 'applied' }),
        });
        await p.act('like', { item: 1 });
        await p.act('like', { item: 2 });
        await p.back();
        expect(p.sent.length).toBe(2);
        expect(p.events.slice(2).map(([n, d]) => [n, d.params.item, d.reason])).toEqual([
            ['conflict', 1, 'permission_denied'], ['synced', 2, undefined],
        ]);
    });

    it('stops at a change that must wait, and gives up after five answers', async () => {
        const p = page({ answer: (b) => (b.item === 1 ? { status: 'retry', reason: 'running' } : { status: 'applied' }) });
        await p.act('like', { item: 1 });
        await p.act('like', { item: 2 });
        await p.back();
        expect(p.sent.map((s) => s.item)).toEqual([1]);
        for (let i = 0; i < 4; i++) await p.back();
        expect(p.sent.map((s) => s.item)).toEqual([1, 1, 1, 1, 1, 2]);
        expect(new Set(p.sent.slice(0, 5).map((s) => s._offline.id)).size).toBe(1);
    });

    it('keeps another user\'s change for them and drops one that is too old', async () => {
        const p = page();
        await p.act('like');
        p.el('q').setAttribute('dj-offline-queue', config({ user: 'bob' }).replace(/&quot;/g, '"'));
        await p.back();
        expect(p.sent).toEqual([]);
        p.el('q').setAttribute('dj-offline-queue', config({ max_age: -1 }).replace(/&quot;/g, '"'));
        await p.back();
        expect(p.sent).toEqual([]);
        expect(p.events.at(-1)).toMatchObject(['conflict', { reason: 'expired' }]);
    });

    it('queues a request that failed under the id it was sent with', async () => {
        const p = page({ answer: (_b, n) => (n === 1 ? new p.window.TypeError('Failed to fetch') : { status: 'duplicate' }) });
        p.setOnline(true);
        await p.act('like', { item: 7 });
        expect((await p.djust.offlineQueue.pending()).length).toBe(1);
        await p.back();
        expect(p.sent.length).toBe(2);
        expect(p.sent[1]._offline.id).toBe(p.sent[0]._offline.id);
        expect(p.events.at(-1)[0]).toBe('synced');
    });

    it('sends one change at a time when flushed twice, and forgets all on clear()', async () => {
        const p = page();
        await p.act('like');
        p.setOnline(true);
        await Promise.all([p.djust.offlineQueue.flush(), p.djust.offlineQueue.flush()]);
        expect(p.sent.length).toBe(1);
        p.setOnline(false);
        await p.act('like');
        await p.djust.offlineQueue.clear();
        await p.back();
        expect(p.sent.length).toBe(1);
    });
});
