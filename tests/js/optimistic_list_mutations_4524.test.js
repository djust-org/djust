/**
 * GA-10 (#4524): Optimistic list mutations (optimistic_append, optimistic_prepend,
 * optimistic_remove) with rollback, VDOM index safety, and strict typed payload
 * form packing (fields metadata).
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'node:fs';
import { packManifest } from './_parameter_manifest.js';

const client = readFileSync('./python/djust/static/djust/client.js', 'utf-8');
const VIEW = 'test.TaskView';
const tick = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));
let dom;

function initialHtml(items = [{ id: 1, title: 'Alpha' }, { id: 2, title: 'Beta' }]) {
    const rows = items
        .map((item, idx) => `<li id="row-${item.id}" dj-id="${10 + idx}">${item.title}</li>`)
        .join('');
    return (
        `<ul id="tasks" dj-id="1">${rows}</ul>` +
        `<template id="task-tpl" dj-id="2">` +
        `<li class="task-row"><span data-dj-optimistic-field="title"></span>` +
        `<em data-dj-optimistic-field="badge"></em></li></template>` +
        `<form id="task-form" dj-id="3">` +
        `<input id="task-title" name="title" value="">` +
        `<input id="task-priority" name="priority" value="2">` +
        `<button id="add-btn" type="submit">Add</button></form>`
    );
}

async function setup({ socket = true, fakeTimers = false, manifest = null, html = initialHtml() } = {}) {
    dom = new JSDOM(`<body><main dj-root dj-view="${VIEW}" dj-id="0">${html}</main></body>`, {
        url: 'http://localhost/',
        runScripts: 'dangerously',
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
        const mountMsg = {
            type: 'mount',
            view: VIEW,
            version: 1,
            html,
            has_ids: true,
            protocol: djust.PROTOCOL,
        };
        if (manifest) mountMsg.parameter_contracts = manifest;
        await ws.handleMessage(mountMsg);
        ws.ws.sent.length = 0;
    }
    const get = (id) => window.document.getElementById(id);
    const rollbacks = [];
    window.document.addEventListener('djust:optimistic-rollback', (event) => {
        rollbacks.push(event.detail);
    });
    if (fakeTimers) {
        vi.useFakeTimers();
        window.setTimeout = setTimeout;
        window.clearTimeout = clearTimeout;
    }
    let version = 1;
    const run = async (chain, origin = get('add-btn')) => {
        const done = chain.exec(origin);
        for (let i = 0; i < 20; i += 1) await Promise.resolve();
        return { done };
    };
    return {
        window,
        document: window.document,
        djust,
        ws,
        get,
        rollbacks,
        run,
        listItems: () => Array.from(get('tasks').querySelectorAll('li')),
        events: () => ws.ws.sent.map((raw) => JSON.parse(raw)).filter((f) => f.type === 'event'),
        reply: (ref, extra = {}) =>
            ws.handleMessage({
                type: 'render',
                source: 'event',
                view: VIEW,
                ref,
                ...(extra.patches ? { version: ++version } : {}),
                ...extra,
            }),
    };
}

afterEach(() => {
    vi.useRealTimers();
    dom?.window.close();
});

describe('optimisticAppend and optimisticPrepend over WebSocket', () => {
    it('appends a pending item immediately and reconciles cleanly on InsertChild patch', async () => {
        const p = await setup();
        const chain = p.djust.js
            .optimisticAppend('#tasks', { text: 'Gamma', class_name: 'pending-row' })
            .push('add_task', { value: { title: 'Gamma' } });

        await p.run(chain);
        let items = p.listItems();
        expect(items.map((el) => el.textContent)).toEqual(['Alpha', 'Beta', 'Gamma']);
        expect(items[2].classList.contains('dj-optimistic-pending')).toBe(true);
        expect(items[2].classList.contains('pending-row')).toBe(true);
        expect(items[2].getAttribute('data-dj-optimistic-pending')).toBe('append');
        expect(items[2].getAttribute('aria-busy')).toBe('true');

        // Server confirms with InsertChild at index 2 (after Alpha, Beta)
        const ref = p.events()[0].ref;
        await p.reply(ref, {
            patches: [
                {
                    type: 'InsertChild',
                    path: [0],
                    d: '1',
                    index: 2,
                    node: {
                        tag: 'li',
                        attrs: { id: 'row-3', 'dj-id': '12' },
                        children: [{ tag: '#text', text: 'Gamma' }],
                    },
                },
            ],
        });

        items = p.listItems();
        expect(items.map((el) => el.textContent)).toEqual(['Alpha', 'Beta', 'Gamma']);
        expect(items[2].id).toBe('row-3');
        expect(items[2].hasAttribute('data-dj-optimistic-pending')).toBe(false);
        expect(p.rollbacks).toEqual([]);
    });

    it('prepends safely without shifting VDOM patch indices on InsertChild at index 0', async () => {
        const p = await setup();
        const chain = p.djust.js
            .optimisticPrepend('#tasks', { text: 'Zero' })
            .push('prepend_task', { value: { title: 'Zero' } });

        await p.run(chain);
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Zero', 'Alpha', 'Beta']);
        expect(p.listItems()[0].getAttribute('data-dj-optimistic-pending')).toBe('prepend');

        // Server inserts real node at index 0 and updates Beta (index 2 after insert)
        const ref = p.events()[0].ref;
        await p.reply(ref, {
            patches: [
                {
                    type: 'InsertChild',
                    path: [0],
                    d: '1',
                    index: 0,
                    node: {
                        tag: 'li',
                        attrs: { id: 'row-0', 'dj-id': '9' },
                        children: [{ tag: '#text', text: 'Zero' }],
                    },
                },
            ],
        });

        const items = p.listItems();
        expect(items.map((el) => el.textContent)).toEqual(['Zero', 'Alpha', 'Beta']);
        expect(items[0].id).toBe('row-0');
        expect(items[0].hasAttribute('data-dj-optimistic-pending')).toBe(false);
        expect(p.rollbacks).toEqual([]);
    });

    it('clones <template> with data-dj-optimistic-field safely escaping HTML and clearing/restoring inputs', async () => {
        const p = await setup();
        const input = p.get('task-title');
        input.value = '<img src=x onerror=alert(1)>';

        const chain = p.djust.js
            .optimisticAppend('#tasks', {
                template: '#task-tpl',
                fields: { title: '#task-title', badge: 'Saving...' },
                clear_input: true,
            })
            .push('add_task');

        await p.run(chain);
        // Input cleared optimistically
        expect(input.value).toBe('');
        const pending = p.listItems()[2];
        expect(pending.classList.contains('task-row')).toBe(true);
        // XSS payload stayed pure textContent (no injected <img> element)
        expect(pending.querySelector('img')).toBeNull();
        expect(pending.querySelector('[data-dj-optimistic-field="title"]').textContent).toBe(
            '<img src=x onerror=alert(1)>'
        );
        expect(pending.querySelector('[data-dj-optimistic-field="badge"]').textContent).toBe(
            'Saving...'
        );

        // Server error triggers rollback AND restores cleared input!
        await p.ws.handleMessage({ type: 'error', error: 'Boom', ref: p.events()[0].ref });
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta']);
        expect(input.value).toBe('<img src=x onerror=alert(1)>');
        expect(p.rollbacks).toEqual([{ op: 'optimistic_append', reason: 'error' }]);
    });

    it.each([
        ['server error', (p, ref) => p.ws.handleMessage({ type: 'error', error: 'Boom', ref }), 'error'],
        ['rate limit', (p, ref) => p.ws.handleMessage({ type: 'rate_limit_exceeded', message: 'slow', ref }), 'rate_limited'],
        ['refusal', (p, ref) => p.reply(ref, { source: 'refusal' }), 'error'],
        ['disconnect', (p) => p.ws.ws.onclose({ code: 1006 }), 'disconnected'],
    ])('rolls back optimisticAppend on %s and dispatches djust:optimistic-rollback', async (_label, fail, reason) => {
        const p = await setup();
        await p.run(p.djust.js.optimisticAppend('#tasks', { text: 'Temp' }).push('add_task'));
        expect(p.listItems()).toHaveLength(3);

        await fail(p, p.events()[0].ref);
        await tick();
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta']);
        expect(p.rollbacks).toEqual([{ op: 'optimistic_append', reason }]);
    });

    it('rolls back on 10s timeout', async () => {
        const p = await setup({ fakeTimers: true });
        await p.run(p.djust.js.optimisticPrepend('#tasks', { text: 'Slow' }).push('add_task'));
        expect(p.listItems()).toHaveLength(3);

        await vi.advanceTimersByTimeAsync(9999);
        expect(p.listItems()).toHaveLength(3);
        await vi.advanceTimersByTimeAsync(1);
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta']);
        expect(p.rollbacks).toEqual([{ op: 'optimistic_prepend', reason: 'timeout' }]);
    });

    it('rolls back a chain with no push immediately when chain ends', async () => {
        const p = await setup();
        await p.djust.js.optimisticAppend('#tasks', { text: 'Orphan' }).exec(p.get('add-btn'));
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta']);
        expect(p.rollbacks).toEqual([{ op: 'optimistic_append', reason: 'cancelled' }]);
    });

    it('preserves concurrent in-flight optimistic inserts across partial confirmation and failure', async () => {
        const p = await setup();
        await p.run(p.djust.js.optimisticAppend('#tasks', { text: 'Third' }).push('add_task'));
        await p.run(p.djust.js.optimisticAppend('#tasks', { text: 'Fourth' }).push('add_task'));
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta', 'Third', 'Fourth']);

        const [first, second] = p.events();
        // First succeeds: server inserts 'Third'; 'Fourth' must stay visible and pending
        await p.reply(first.ref, {
            patches: [
                {
                    type: 'InsertChild',
                    path: [0],
                    d: '1',
                    index: 2,
                    node: {
                        tag: 'li',
                        attrs: { id: 'row-3', 'dj-id': '12' },
                        children: [{ tag: '#text', text: 'Third' }],
                    },
                },
            ],
        });
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta', 'Third', 'Fourth']);
        expect(p.listItems()[2].id).toBe('row-3');
        expect(p.listItems()[3].getAttribute('data-dj-optimistic-pending')).toBe('append');

        // Second fails: only 'Fourth' rolls back
        await p.ws.handleMessage({ type: 'error', error: 'Validation failed', ref: second.ref });
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta', 'Third']);
        expect(p.rollbacks).toEqual([{ op: 'optimistic_append', reason: 'error' }]);
    });
});

describe('optimisticRemove over WebSocket', () => {
    it('hides item in place (preserving VDOM indices) and removes cleanly on RemoveChild patch', async () => {
        const p = await setup();
        const chain = p.djust.js.optimisticRemove('#row-1').push('delete_task', { value: { id: 1 } });

        await p.run(chain);
        const row1 = p.get('row-1');
        expect(row1.hasAttribute('hidden')).toBe(true);
        expect(row1.getAttribute('aria-hidden')).toBe('true');
        expect(row1.getAttribute('data-dj-optimistic-pending')).toBe('remove');
        expect(row1.classList.contains('dj-optimistic-pending')).toBe(true);

        // Server removes index 0 (row-1) — index still matches because row-1 wasn't detached!
        await p.reply(p.events()[0].ref, {
            patches: [{ type: 'RemoveChild', path: [0], d: '1', index: 0 }],
        });
        expect(p.get('row-1')).toBeNull();
        expect(p.listItems().map((el) => el.id)).toEqual(['row-2']);
        expect(p.rollbacks).toEqual([]);
    });

    it('restores hidden element on server error and dispatches djust:optimistic-rollback', async () => {
        const p = await setup();
        await p.run(p.djust.js.optimisticRemove('#row-2', { pending_class: 'fading' }).push('delete_task'));
        const row2 = p.get('row-2');
        expect(row2.hasAttribute('hidden')).toBe(true);
        expect(row2.classList.contains('fading')).toBe(true);

        await p.ws.handleMessage({ type: 'error', error: 'Forbidden', ref: p.events()[0].ref });
        expect(row2.hasAttribute('hidden')).toBe(false);
        expect(row2.hasAttribute('aria-hidden')).toBe(false);
        expect(row2.hasAttribute('data-dj-optimistic-pending')).toBe(false);
        expect(row2.classList.contains('fading')).toBe(false);
        expect(p.rollbacks).toEqual([{ op: 'optimistic_remove', reason: 'error' }]);
    });
});

describe('optimistic list mutations over HTTP fallback', () => {
    const answer = (data, init = {}) => ({
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => data,
        ...init,
    });

    it('reconciles on HTTP answer and keeps domShape stable while pending insert is present', async () => {
        const p = await setup({ socket: false });
        const root = p.document.querySelector('[dj-root]');
        const baselineShape = p.djust.domShape(root);

        let resolveFetch;
        p.window.fetch.mockReturnValue(new Promise((r) => { resolveFetch = r; }));

        const { done } = await p.run(
            p.djust.js.optimisticAppend('#tasks', { text: 'HTTP Item' }).push('add_task')
        );
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta', 'HTTP Item']);
        // Pending optimistic insert does not distort server baseline domShape!
        expect(p.djust.domShape(root)).toBe(baselineShape);

        resolveFetch(
            answer({
                type: 'render',
                html: initialHtml([
                    { id: 1, title: 'Alpha' },
                    { id: 2, title: 'Beta' },
                    { id: 3, title: 'HTTP Item' },
                ]),
                version: 1,
                effects: [],
            })
        );
        await done;
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta', 'HTTP Item']);
        expect(p.listItems()[2].hasAttribute('data-dj-optimistic-pending')).toBe(false);
        expect(p.rollbacks).toEqual([]);
    });

    it.each([
        ['HTTP 500 error', (f) => f.mockResolvedValue(answer({ error: 'Boom' }, { ok: false, status: 500 })), 'error'],
        ['network failure', (f) => f.mockRejectedValue(new TypeError('Failed to fetch')), 'disconnected'],
    ])('rolls back over HTTP fallback on %s', async (_name, arrange, reason) => {
        const p = await setup({ socket: false });
        arrange(p.window.fetch);
        await (await p.run(p.djust.js.optimisticAppend('#tasks', { text: 'Fail' }).push('add_task'))).done;
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Beta']);
        expect(p.rollbacks).toEqual([{ op: 'optimistic_append', reason }]);
    });
});

describe('dj-submit JS command chain + strict typed payload fields packing', () => {
    const typedManifest = packManifest({
        version: 1,
        owners: [
            {
                view_id: null,
                component_id: null,
                handlers: {
                    create_task: {
                        policy: 'strict',
                        coerce_types: true,
                        parameters: [
                            {
                                name: 'payload',
                                type: 'dataclass[TaskPayload]',
                                kind: 'positional_or_keyword',
                                required: true,
                                reduced_checking: false,
                                fields: ['title', 'priority'],
                            },
                        ],
                    },
                },
            },
        ],
    });

    it('captures form fields before clear_input, packs into structured payload, and rolls back on error', async () => {
        const chainAttr = JSON.stringify([
            ['optimistic_append', { to: '#tasks', from_input: '#task-title', clear_input: true }],
            ['push', { event: 'create_task' }],
        ]);
        const html =
            `<ul id="tasks" dj-id="1"><li id="row-1" dj-id="10">Alpha</li></ul>` +
            `<form id="task-form" dj-id="2" dj-submit='${chainAttr}'>` +
            `<input type="hidden" name="csrfmiddlewaretoken" value="tok123">` +
            `<input id="task-title" name="title" value="Ship GA-10">` +
            `<input id="task-priority" name="priority" value="4">` +
            `<input name="ignored_extra" value="not-in-fields">` +
            `<button type="submit">Add</button></form>`;

        const p = await setup({ manifest: typedManifest, html });
        const form = p.get('task-form');
        const titleInput = p.get('task-title');

        form.dispatchEvent(new p.window.Event('submit', { bubbles: true, cancelable: true }));
        await tick(10);

        // Input cleared optimistically & pending item added
        expect(titleInput.value).toBe('');
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha', 'Ship GA-10']);

        // Packed into single structured payload parameter; csrfmiddlewaretoken & undeclared fields excluded!
        const events = p.events();
        expect(events).toHaveLength(1);
        expect(events[0].event).toBe('create_task');
        expect(events[0].params).toEqual({
            payload: { title: 'Ship GA-10', priority: '4' },
        });

        // On server error, item rolls back AND input value is restored!
        await p.ws.handleMessage({ type: 'error', error: 'Invalid', ref: events[0].ref });
        expect(p.listItems().map((el) => el.textContent)).toEqual(['Alpha']);
        expect(titleInput.value).toBe('Ship GA-10');
        expect(p.rollbacks).toEqual([{ op: 'optimistic_append', reason: 'error' }]);
    });

    it('packs plain dj-submit form fields into structured payload and accepts dj-value-*:object', async () => {
        const html =
            `<form id="plain-form" dj-id="2" dj-submit="create_task">` +
            `<input type="hidden" name="csrfmiddlewaretoken" value="tok">` +
            `<input name="title" value="Plain Form">` +
            `<input name="priority" value="3">` +
            `<button type="submit">Save</button></form>` +
            `<button id="obj-btn" dj-id="3" dj-click="create_task" ` +
            `dj-value-payload:object='{"title":"Obj Click","priority":5}'>Quick</button>`;

        const p = await setup({ manifest: typedManifest, html });

        p.get('plain-form').dispatchEvent(new p.window.Event('submit', { bubbles: true, cancelable: true }));
        await tick(10);
        expect(p.events()[0]).toMatchObject({
            event: 'create_task',
            params: { payload: { title: 'Plain Form', priority: '3' } },
        });

        p.get('obj-btn').click();
        await tick(10);
        expect(p.events()[1]).toMatchObject({
            event: 'create_task',
            params: { payload: { title: 'Obj Click', priority: 5 } },
        });
    });
});
