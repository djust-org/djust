import {it, expect} from 'vitest';
import {JSDOM} from 'jsdom';
import {readFileSync} from 'node:fs';

const client = readFileSync('./python/djust/static/djust/client.js', 'utf8');

it.each(['djust:before-navigate', 'turbo:before-visit', 'pagehide'])('aborts pending HTTP work on %s', async event => {
    const dom = new JSDOM('<!doctype html><body><button id="save" dj-click="save" dj-loading.disable>Save</button></body>', {
        url: 'http://localhost/', runScripts: 'dangerously',
    });
    try {
        dom.window.eval(client);
        const signals = [];
        dom.window.fetch = (_url, options) => new Promise((_resolve, reject) => {
            signals.push(options.signal);
            options.signal?.addEventListener('abort', () => reject(new dom.window.DOMException('Aborted', 'AbortError')));
        });
        const button = dom.window.document.getElementById('save');
        dom.window.djust.globalLoadingManager.scanAndRegister();
        const pending = dom.window.djust.handleEvent('save', {_targetElement: button});
        expect(signals[0]).toBeDefined();
        dom.window.dispatchEvent(new dom.window.CustomEvent(event));
        expect(signals[0].aborted).toBe(true);
        await pending;
        expect(button.disabled).toBe(false);
        expect(dom.window.djust._getEventSeqState().pendingEventRefs).toEqual([]);
        // A subsequent page's request is owned independently.
        dom.window.fetch = async (_url, options) => {
            expect(options.signal.aborted).toBe(false);
            return {ok: true, json: async () => ({})};
        };
        await dom.window.djust.handleEvent('save', {_targetElement: button});
    } finally { dom.window.close(); }
});

it.each(['headers', 'body', 'navigation'])('drops an outgoing-page HTTP response after replacement during %s', async boundary => {
    const dom = new JSDOM('<!doctype html><body><div dj-root><button id="save" dj-click="save" dj-loading.disable>Save</button></div></body>', {
        url: 'http://localhost/', runScripts: 'dangerously',
    });
    try {
        dom.window.eval(client);
        let release;
        const gate = new Promise(resolve => { release = resolve; });
        const data = {type: 'render', effects: [{kind: 'page_metadata', title: 'stale'}]};
        dom.window.djust.pageMetadata = {handlePageMetadata: cmd => { dom.window.document.title = cmd.title; }};
        dom.window.fetch = boundary === 'headers'
            ? () => gate
            : async () => ({ok: true, json: () => gate});
        const button = dom.window.document.getElementById('save');
        dom.window.djust.globalLoadingManager.scanAndRegister();
        const pending = dom.window.djust.handleEvent('save', {_targetElement: button});
        await Promise.resolve();
        if (boundary === 'navigation') {
            dom.window.dispatchEvent(new dom.window.CustomEvent('djust:before-navigate'));
        } else {
            dom.window.document.querySelector('[dj-root]').outerHTML = '<div dj-root>New page</div>';
        }
        dom.window.document.title = 'New page';
        release(boundary === 'headers' ? {ok: true, json: async () => data} : data);
        await pending;
        expect(dom.window.document.title).toBe('New page');
        expect(dom.window.djust._getEventSeqState().pendingEventRefs).toEqual([]);
    } finally { dom.window.close(); }
});

it.each([false, true])('HTTP completion releases only its own loading request (failure=%s)', async failure => {
    const dom = new JSDOM('<!doctype html><body><button id="save" dj-click="save" dj-loading.disable>Save</button></body>', {
        url: 'http://localhost/', runScripts: 'dangerously',
    });
    try {
        dom.window.eval(client);
        const requests = [];
        dom.window.fetch = () => new Promise(resolve => requests.push(resolve));
        const button = dom.window.document.getElementById('save');
        dom.window.djust.globalLoadingManager.scanAndRegister();
        const first = dom.window.djust.handleEvent('save', {_targetElement: button});
        const second = dom.window.djust.handleEvent('save', {_targetElement: button});
        // HTTP events are sent one at a time; the second is registered (its
        // loading state is on) but waits for the first to finish.
        expect(requests.length).toBe(1);
        requests[0]({ok: !failure, status: failure ? 500 : 200, json: async () => ({})});
        await first;
        expect(button.disabled).toBe(true);
        await new Promise(resolve => setTimeout(resolve, 0));
        expect(requests.length).toBe(2);
        requests[1]({ok: true, json: async () => ({})});
        await second;
        expect(button.disabled).toBe(false);
        expect(dom.window.djust._getEventSeqState().pendingEventRefs).toEqual([]);
    } finally {
        dom.window.close();
    }
});


it('a repeated event is sent again: the client keeps no responses (#4501)', async () => {
    const dom = new JSDOM('<!doctype html><body><button id="save" dj-click="save">Save</button></body>', {
        url: 'http://localhost/', runScripts: 'dangerously',
    });
    try {
        dom.window.eval(client);
        const bodies = [];
        dom.window.fetch = async (_url, options) => {
            bodies.push(JSON.parse(options.body));
            return {ok: true, json: async () => ({patches: []})};
        };
        await dom.window.djust.handleEvent('save', {value: 'same'});
        await dom.window.djust.handleEvent('save', {value: 'same'});
        expect(bodies).toEqual([{value: 'same'}, {value: 'same'}]);
        for (const name of ['setCacheConfig', 'clearCache', 'invalidateCache']) {
            expect(dom.window.djust[name]).toBeUndefined();
        }
    } finally { dom.window.close(); }
});
