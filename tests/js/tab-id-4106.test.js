import {it, expect} from 'vitest';
import {JSDOM} from 'jsdom';
import {readFileSync} from 'node:fs';
import { readClientSource } from '../../scripts/client-source.mjs';

// #4106: the page GET puts <meta name="djust-tab"> in the document; the client
// sends that id back on every fallback POST (and on its mount frames), so the
// server keeps one saved state per tab.
const client = readFileSync('./python/djust/static/djust/client.js', 'utf8');

function page(head) {
    const dom = new JSDOM(
        `<!doctype html><head>${head}</head><body><div dj-root dj-view="app.View">`
        + '<p id="n">0</p><button id="go" dj-click="bump">Go</button></div></body>',
        {url: 'http://localhost/', runScripts: 'dangerously'},
    );
    dom.window.eval(client);
    return dom;
}

async function postedHeaders(dom) {
    const win = dom.window;
    let seen = null;
    win.fetch = async (_url, init) => {
        seen = init.headers;
        return {ok: true, json: async () => ({type: 'render'})};
    };
    await win.djust.handleEvent('bump', {_targetElement: win.document.getElementById('go')});
    return seen;
}

it('the fallback POST carries the tab id the page was given', async () => {
    const dom = page('<meta name="djust-tab" content="tab-aaaaaaaa">');
    try {
        const headers = await postedHeaders(dom);
        expect(headers['X-Djust-Tab']).toBe('tab-aaaaaaaa');
        expect(headers['X-Djust-Event']).toBe('bump');
    } finally { dom.window.close(); }
});

it('after a navigation that merged a new head in, the newest tab id is the one sent', async () => {
    const dom = page(
        '<meta name="djust-tab" content="tab-old-page">'
        + '<meta name="djust-tab" content="tab-new-page">',
    );
    try {
        expect((await postedHeaders(dom))['X-Djust-Tab']).toBe('tab-new-page');
    } finally { dom.window.close(); }
});

it('a djust-tab meta in the body is page content, not the id', async () => {
    const dom = page('<meta name="djust-tab" content="tab-in-head1">');
    try {
        const stray = dom.window.document.createElement('meta');
        stray.setAttribute('name', 'djust-tab');
        stray.setAttribute('content', 'tab-from-body');
        dom.window.document.body.appendChild(stray);
        expect((await postedHeaders(dom))['X-Djust-Tab']).toBe('tab-in-head1');
    } finally { dom.window.close(); }
});

it('a page without a tab id sends an empty one, which selects nothing', async () => {
    const dom = page('');
    try {
        expect((await postedHeaders(dom))['X-Djust-Tab']).toBe('');
    } finally { dom.window.close(); }
});

it('the socket mount frame, the SSE mount frames and the stream URL all read the same id', () => {
    const source = name => readClientSource(`./python/djust/static/djust/src/${name}`);
    expect(source('03-websocket.ts')).toMatch(/type: 'mount',[\s\S]{0,120}tab: djustTabId\(\)/);
    expect(source('03b-sse.ts').match(/tab: djustTabId\(\)/g)).toHaveLength(2);
    expect(source('03b-sse.ts')).toContain("urlParams.set('_djust_tab', djustTabId())");
    // #4108's resync request restores the same tab's state.
    expect(source('11-event-handler.ts')).toMatch(/'X-Djust-Resync': '1',[\s\S]{0,160}'X-Djust-Tab': djustTabId\(\)/);
});

// Where the server puts the meta (`page_with_tab`; the same shapes are pinned
// in python/djust/tests/test_automatic_state_4107.py): before </head> when the
// page has a head, else right after <html>, else after the doctype, else in
// front. In every shape the browser's parse leaves it in document.head, and a
// doctype is never preceded by it (that would mean quirks mode).
const META = '<meta name="djust-tab" content="tab-placed01">';
const REST = '<div dj-root dj-view="app.View"><p id="n">0</p>'
    + '<button id="go" dj-click="bump">Go</button></div>';
const SHAPES = {
    'a head': [`<!DOCTYPE html><html><head><title>t</title>${META}</head><body>${REST}</body></html>`, true],
    'no head': [`<html>${META}<body>${REST}</body></html>`, false],
    'a doctype and no head': [`<!DOCTYPE html><html lang="en">${META}<body>${REST}</body></html>`, true],
    'a doctype and no html tag': [`<!DOCTYPE html>${META}${REST}`, true],
    'only a fragment': [`${META}${REST}`, false],
};

for (const [name, [html, standards]] of Object.entries(SHAPES)) {
    it(`a page with ${name}: the id is in document.head and is the one sent`, async () => {
        const dom = new JSDOM(html, {url: 'http://localhost/', runScripts: 'dangerously'});
        dom.window.eval(client);
        try {
            const doc = dom.window.document;
            expect(doc.head.querySelectorAll('meta[name="djust-tab"]').length).toBe(1);
            expect(doc.body.querySelector('meta[name="djust-tab"]')).toBeNull();
            expect(doc.getElementById('go')).not.toBeNull();
            expect(doc.compatMode).toBe(standards ? 'CSS1Compat' : 'BackCompat');
            expect((await postedHeaders(dom))['X-Djust-Tab']).toBe('tab-placed01');
        } finally { dom.window.close(); }
    });
}
