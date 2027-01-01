/**
 * #4007 — the core bundle loads optional client chunks only when the page
 * uses them (src/13c-chunk-loader.ts, scripts/build-client.sh CHUNK_SPECS).
 *
 * These tests load the real built files through a JSDOM resource loader, so
 * the client script has a src, a nonce and (optionally) data-djust-chunks,
 * exactly as the LiveView injects it, and every chunk the core asks for is a
 * real network request the test can see.
 *
 * The behaviour of each chunked module is covered by its own tests, which
 * also run against core + chunks in the `split-build` vitest project
 * (tests/js/_split_build_setup.js).
 */

import { clientImports } from '../../scripts/client-source.mjs';
import { describe, it, expect } from 'vitest';
import { JSDOM, requestInterceptor } from 'jsdom';
import { Linter } from 'eslint';
import fs from 'fs';
import path from 'path';

const STATIC = path.resolve('python/djust/static/djust');
const CHUNKS = ['uploads', 'virtual-list', 'cursor-overlay', 'tutorial', 'service-worker',
    // #4320
    'component-behaviors', 'keyboard-nav', 'error-overlay', 'dj-style', 'flip', 'transitions',
    'infinite-scroll', 'prefetch', 'track-static', 'dialog',
    // #4519
    'js-commands', 'local-bindings', 'lazy-hydration', 'drafts', 'widgets', 'streaming',
    'child-view', 'dj-mutation', 'form-polish', 'activity', 'lazy-fill', 'colocated-hooks',
    'audio', 'sticky-scroll', 'flash', 'server-functions', 'dj-layout',
    // #4531
    'offline-queue',
    // #4526
    'hooks', 'model-binding', 'loading-states', 'navigation'];
const NONCE = 'n0nce-4007';

// Serves python/djust/static/djust/** for /static/djust/** (and /hashed/**,
// standing in for ManifestStaticFilesStorage names); records every request.
// `hold` names chunks whose responses wait until `release(name)`; a held
// chunk never released stalls like a request that gets no answer.
function staticLoader(hold = []) {
    const requests = [];
    const gates = {};
    for (const name of hold) {
        let open;
        gates[name] = { promise: new Promise((r) => { open = r; }), open: () => open() };
    }
    const interceptor = requestInterceptor(async (request) => {
        const u = new URL(request.url);
        requests.push(u.pathname + u.search);
        const held = Object.keys(gates).find((n) => u.pathname.includes('/chunks/' + n + '.'));
        if (held) await gates[held].promise;
        const rel = u.pathname.replace(/^\/static\/djust\//, '').replace(/^\/hashed\//, '');
        const file = path.join(STATIC, rel.replace(/\.abc123\./, '.'));
        if (!file.startsWith(STATIC) || !fs.existsSync(file)) {
            return new Response('not found', { status: 404 });
        }
        return new Response(fs.readFileSync(file, 'utf-8'), {
            headers: { 'Content-Type': 'application/javascript' },
        });
    });
    return {
        requests,
        resources: { interceptors: [interceptor] },
        release: (name) => gates[name].open(),
    };
}

function page(body, { bundle = 'client-core.js', chunkMap = null, extraHead = '', swController = false, hold = [], setup = null } = {}) {
    const loader = staticLoader(hold);
    const mapAttr = chunkMap
        ? ` data-djust-chunks="${JSON.stringify(chunkMap).replace(/"/g, '&quot;')}"`
        : '';
    const dom = new JSDOM(`<!DOCTYPE html><html><head>
<script nonce="${NONCE}">window.DJUST_USE_WEBSOCKET = false; window.djust = { _chunkLoadTimeoutMs: 300 };</script>${extraHead}
</head><body>${body}
<script src="/static/djust/${bundle}" nonce="${NONCE}"${mapAttr}></script>
</body></html>`, {
        url: 'http://localhost/page/',
        runScripts: 'dangerously',
        resources: loader.resources,
        pretendToBeVisual: true,
        beforeParse(window) {
            window.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} };
            if (setup) setup(window);
            if (swController) {
                Object.defineProperty(window.navigator, 'serviceWorker', {
                    value: { controller: { postMessage() {} }, addEventListener() {} },
                });
            }
        },
    });
    return { dom, window: dom.window, loader };
}

async function until(predicate, what) {
    for (let i = 0; i < 200; i++) {
        if (predicate()) return;
        await new Promise((r) => setTimeout(r, 10));
    }
    throw new Error('timed out waiting for ' + what);
}

const chunkRequests = (loader) => loader.requests.filter((p) => p.includes('/chunks/'));

describe('core bundle: chunks load only when used (#4007)', () => {
    it('a page using no chunked feature loads no chunk', async () => {
        const { window, loader } = page('<div dj-view="app.V"><button dj-click="go">x</button></div>');
        await until(() => window.djustInitialized, 'init');
        expect(window.djust._clientBundle).toBe('core');
        expect(chunkRequests(loader)).toEqual([]);
        expect(window.document.querySelectorAll('script[data-djust-chunk]').length).toBe(0);
        // The lazy stubs stand in for the absent modules.
        expect(window.djust.uploads._djustStub).toBe(true);
        expect(typeof window.djust.initVirtualLists).toBe('undefined');
    });

    it('dj-virtual loads the virtual-list chunk, with the nonce, before init', async () => {
        const items = Array.from({ length: 50 }, (_, i) => `<div data-key="${i}">row ${i}</div>`).join('');
        const { window, loader } = page(
            `<div dj-view="app.V"><div id="vl" dj-virtual="items" dj-virtual-item-height="20" style="height:100px;overflow:auto">${items}</div></div>`
        );
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/virtual-list.js']);
        const tag = window.document.querySelector('script[data-djust-chunk="virtual-list"]');
        expect(tag.getAttribute('nonce')).toBe(NONCE);
        // Init ran after the chunk: the list was virtualized by djustInit.
        expect(typeof window.djust.initVirtualLists).toBe('function');
        expect(window.document.querySelectorAll('#vl [data-key]').length).toBeLessThan(50);
    });

    it('the minified core asks for minified chunks', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div dj-hook="CursorOverlay"><textarea></textarea></div></div>', {
            bundle: 'client-core.min.js',
        });
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/cursor-overlay.min.js',
            '/static/djust/chunks/hooks.min.js']);
        expect(typeof window.djust.hooks.CursorOverlay.mounted).toBe('function');
    });

    it('data-djust-chunks URLs (static(), hashed) win over the relative path', async () => {
        const { window, loader } = page('<div id="dj-tutorial-bubble"></div><div dj-view="app.V"></div>', {
            chunkMap: { tutorial: '/hashed/chunks/tutorial.abc123.js' },
        });
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/hashed/chunks/tutorial.abc123.js']);
        expect(typeof window.djust._tutorialBubble.handleNarrate).toBe('function');
    });

    it('a mount declaring uploads loads the chunk and replays the configs', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual([]);
        window.djust.uploads.setConfigs({ avatar: { max_file_size: 10 } });
        await until(() => !window.djust.uploads._djustStub, 'uploads chunk');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/uploads.js']);
        expect(typeof window.djust.uploads.handleProgress).toBe('function');
        expect(typeof window.djust.uploads.activeUploads).toBe('object');
    });

    it('dj-upload loads the uploads chunk and binds the input at init', async () => {
        const { window, loader } = page('<div dj-view="app.V"><input type="file" dj-upload="avatar"></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/uploads.js']);
        expect(window.djust.uploads._djustStub).toBeUndefined();
    });

    it('djust.registerServiceWorker() loads the service-worker chunk then forwards', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>');
        await until(() => window.djustInitialized, 'init');
        const stub = window.djust.registerServiceWorker;
        const result = await stub({ instantShell: true });
        // JSDOM has no navigator.serviceWorker: the real function resolves null.
        expect(result).toBe(null);
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/service-worker.js']);
        expect(window.djust.registerServiceWorker).not.toBe(stub);
        expect(typeof window.djust._sw.lookupVdom).toBe('function');
    });

    it('a page a service worker controls loads the service-worker chunk at init', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>', { swController: true });
        await until(() => window.djustInitialized, 'init');
        // #4320: the hover prefetch layer posts to the worker, so it comes too.
        expect(chunkRequests(loader).sort()).toEqual(['/static/djust/chunks/prefetch.js',
            '/static/djust/chunks/service-worker.js']);
        expect(window.djust._sw._djustStub).toBeUndefined();
        expect(typeof window.djust._sw.syncIdentity).toBe('function');
    });

    it('a TurboNav page swap loads the new page\'s chunks before reinit', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>');
        await until(() => window.djustInitialized, 'init');
        window.document.body.innerHTML =
            '<div dj-view="app.W"><div dj-virtual="x" dj-virtual-item-height="20"><div data-key="1">a</div></div></div>';
        window.dispatchEvent(new window.Event('turbo:load'));
        await until(() => chunkRequests(loader).length === 1 && typeof window.djust.initVirtualLists === 'function',
            'virtual-list chunk');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/virtual-list.js']);
    });

    it('a chunk loads once however many callers ask', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>');
        await until(() => window.djustInitialized, 'init');
        await Promise.all([
            window.djust.loadClientChunk('tutorial'),
            window.djust.loadClientChunk('tutorial'),
        ]);
        await window.djust.loadClientChunk('tutorial');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/tutorial.js']);
        await expect(window.djust.loadClientChunk('nope')).rejects.toThrow(/unknown client chunk/);
    });

    it('a chunk that fails to load is reported and init still runs', async () => {
        const { window } = page('<div dj-view="app.V"><div dj-virtual="x"></div></div>', {
            chunkMap: { 'virtual-list': '/nowhere/chunks/missing.js' },
        });
        const errors = [];
        window.console.error = (...a) => errors.push(a.join(' '));
        await until(() => window.djustInitialized, 'init');
        expect(errors.some((e) => e.includes('failed to load client chunk virtual-list'))).toBe(true);
    });
});

describe('minified bundles read the same names as their sources', () => {
    // A name that is free in the minified file but bound in the source is a
    // ReferenceError waiting in production only: the readable bundle, which
    // DEBUG serves and most tests load, is fine.
    const freeNames = (file) => new Set(new Linter().verify(fs.readFileSync(path.join(STATIC, file), 'utf-8'), {
        languageOptions: { ecmaVersion: 2022, sourceType: 'script' },
        linterOptions: { reportUnusedDisableDirectives: 'off' },
        rules: { 'no-undef': 'error' },
    }).filter((m) => m.ruleId === 'no-undef').map((m) => m.message.match(/'(.+?)'/)[1]));

    for (const base of ['client', 'client-core', ...CHUNKS.map((c) => `chunks/${c}`)]) {
        it(`${base}.min.js`, () => {
            const source = freeNames(`${base}.js`);
            expect(source.has('window')).toBe(true);
            expect([...freeNames(`${base}.min.js`)].filter((n) => !source.has(n))).toEqual([]);
        }, 30000);
    }

    it('the minified core hands the chunks working bindings', async () => {
        const { window } = page('<div dj-view="app.V"><input type="file" dj-upload="avatar"></div>', {
            bundle: 'client-core.min.js',
        });
        await until(() => window.djustInitialized, 'init');
        const scope = window.djust._chunkScope;
        expect(scope.liveViewWS).toBe(window.djust.liveViewInstance);
        expect(scope.liveViewWS).toBeTruthy();
        expect(scope.isWSConnected()).toBeFalsy();
        expect(scope._djustOutsideFocus).toBe(null);
    });
});

describe('core bundle: features a patch renders after init (#4007)', () => {
    // reinitAfterDOMUpdate() is what every patch, html_update and
    // live_redirect mount runs over the updated subtree.
    it('a dj-virtual list a patch renders loads its chunk and is virtualized', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="tab"></div></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual([]);
        const rows = Array.from({ length: 50 }, (_, i) => `<div data-key="${i}">row ${i}</div>`).join('');
        const tab = window.document.getElementById('tab');
        tab.innerHTML = `<div id="vl" dj-virtual="items" dj-virtual-item-height="20" style="height:100px;overflow:auto">${rows}</div>`;
        window.djust.reinitAfterDOMUpdate(tab);
        await until(() => window.document.querySelectorAll('#vl [data-key]').length < 50, 'virtualized list');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/virtual-list.js']);
    });

    it('a CursorOverlay hook a patch renders loads its chunk and is mounted', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="tab"></div></div>');
        await until(() => window.djustInitialized, 'init');
        const tab = window.document.getElementById('tab');
        tab.innerHTML = '<div id="co" dj-hook="CursorOverlay"><textarea></textarea></div>';
        window.djust.reinitAfterDOMUpdate(tab);
        // mounted() adds the overlay and the measuring mirror to the hook element.
        await until(() => window.document.getElementById('co').children.length === 3, 'mounted hook');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/cursor-overlay.js',
            '/static/djust/chunks/hooks.js']);
    });

    it('a chunk URL from another origin is refused, not loaded', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="tab"></div></div>', {
            chunkMap: { 'virtual-list': 'https://elsewhere.example/chunks/virtual-list.js' },
        });
        const errors = [];
        window.console.error = (...a) => errors.push(a.join(' '));
        await until(() => window.djustInitialized, 'init');
        const tab = window.document.getElementById('tab');
        tab.innerHTML = '<div dj-virtual="x"></div>';
        window.djust.reinitAfterDOMUpdate(tab);
        await until(() => errors.length === 1, 'failure report');
        expect(chunkRequests(loader)).toEqual([]);
    });

    it('a chunk that failed is not requested again on every patch', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="tab"></div></div>', {
            chunkMap: { 'virtual-list': '/nowhere/chunks/missing.js' },
        });
        const errors = [];
        window.console.error = (...a) => errors.push(a.join(' '));
        await until(() => window.djustInitialized, 'init');
        const tab = window.document.getElementById('tab');
        tab.innerHTML = '<div dj-virtual="x"></div>';
        window.djust.reinitAfterDOMUpdate(tab);
        await until(() => errors.length === 1, 'failure report');
        window.djust.reinitAfterDOMUpdate(tab);
        window.djust.reinitAfterDOMUpdate(tab);
        await new Promise((r) => setTimeout(r, 50));
        expect(chunkRequests(loader)).toEqual(['/nowhere/chunks/missing.js']);
        expect(errors.length).toBe(1);
    });
});

describe('core bundle: stalled and slow chunks (#4007)', () => {
    it('a chunk request that never answers times out and init proceeds', async () => {
        const { window } = page('<div dj-view="app.V"><div dj-virtual="x"></div></div>', { hold: ['virtual-list'] });
        const errors = [];
        window.console.error = (...a) => errors.push(a.join(' '));
        await until(() => window.djustInitialized, 'init after timeout');
        expect(errors.some((e) => e.includes('did not load within 300 ms'))).toBe(true);
    });

    it('an upload push event that arrives while the uploads chunk loads reaches it', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>', { hold: ['uploads'] });
        await until(() => window.djustInitialized, 'init');
        const seen = [];
        window.addEventListener('djust:push_event', (e) => seen.push(e.detail.event));
        window.djust.uploads.setConfigs({ avatar: {} });
        await until(() => chunkRequests(loader).length === 1, 'uploads request');
        const ws = window.djust.liveViewInstance;
        await ws.handleMessage({ type: 'render', effects: [{ kind: 'push_event', event: 'djust:upload_progress', payload: { ref: 'r1' } }] });
        await ws.handleMessage({ type: 'render', effects: [{ kind: 'push_event', event: 'other', payload: {} }] });
        // Held, not lost: the unrelated event went through at once.
        expect(seen).toEqual(['other']);
        loader.release('uploads');
        await until(() => !window.djust.uploads._djustStub && seen.length === 2, 'uploads chunk');
        expect(seen).toEqual(['other', 'djust:upload_progress']);
    });
});

describe('core bundle: the slice-2 chunks (#4320)', () => {
    // Markup that needs each chunk, and what the loaded module provides.
    const CASES = [
        ['component-behaviors', '<div class="combobox"><input class="combobox-input"></div>',
            (w) => w.document._djustComponentBehaviors === true],
        ['keyboard-nav', '<div role="tablist"><button role="tab">a</button></div>',
            (w) => typeof w.djust.keyboardNav._handleKeydown === 'function'],
        ['flip', '<ul dj-flip><li>a</li></ul>', (w) => typeof w.djust.flip._install === 'function'],
        ['transitions', '<div dj-transition="a b c">x</div>',
            (w) => typeof w.djust.maybeDeferRemoval === 'function' && !!w.djust.djTransitionGroup],
        ['transitions', '<div dj-remove="fade">x</div>', (w) => typeof w.djust.maybeDeferRemoval === 'function'],
        ['infinite-scroll', '<ul dj-viewport-bottom="more"><li>a</li></ul>',
            (w) => w.djust._infiniteScrollTracked() === 1],
        ['prefetch', '<a href="/next/" dj-prefetch>next</a>', (w) => !!w.djust._intentPrefetch],
        ['dialog', '<dialog dj-dialog="open">hi</dialog>',
            (w) => w.document.querySelector('dialog').hasAttribute('open')],
    ];

    for (const [name, markup, ready] of CASES) {
        it(`${markup} loads the ${name} chunk before init`, async () => {
            const { window, loader } = page(`<div dj-view="app.V">${markup}</div>`);
            await until(() => window.djustInitialized, 'init');
            expect(chunkRequests(loader)).toEqual([`/static/djust/chunks/${name}.js`]);
            expect(window.document.querySelector(`script[data-djust-chunk="${name}"]`).getAttribute('nonce'))
                .toBe(NONCE);
            expect(ready(window)).toBe(true);
        });
    }

    it('dj-track-static in the head loads track-static, which snapshots the page-load assets', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>', {
            extraHead: '<link dj-track-static rel="stylesheet" href="/static/app.css">',
        });
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/track-static.js']);
        expect(window.djust.djTrackStatic._trackedUrls()).toEqual(['/static/app.css']);
    });

    it('a page that uses several chunks requests them all at once, before init', async () => {
        const { window, loader } = page(
            '<div dj-view="app.V"><dialog dj-dialog="close"></dialog><ul dj-flip></ul><div class="kanban"></div></div>',
            { hold: ['dialog', 'flip', 'component-behaviors'] });
        await until(() => chunkRequests(loader).length === 3, 'three requests');
        expect(window.djustInitialized).toBeFalsy();
        loader.release('dialog');
        loader.release('flip');
        loader.release('component-behaviors');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader).sort()).toEqual(['/static/djust/chunks/component-behaviors.js',
            '/static/djust/chunks/dialog.js', '/static/djust/chunks/flip.js']);
    });

    it('DEBUG loads the error overlay; without DEBUG it is never requested', async () => {
        const dbg = page('<div dj-view="app.V"></div>', {
            extraHead: '<script nonce="' + NONCE + '">window.DEBUG_MODE = true;</script>',
        });
        await until(() => dbg.window.djustInitialized, 'init');
        expect(chunkRequests(dbg.loader)).toEqual(['/static/djust/chunks/error-overlay.js']);
        dbg.window.dispatchEvent(new dbg.window.CustomEvent('djust:error', { detail: { error: 'boom' } }));
        expect(dbg.window.document.getElementById('djust-error-overlay').textContent).toContain('boom');

        const prod = page('<div dj-view="app.V"></div>');
        await until(() => prod.window.djustInitialized, 'init');
        expect(chunkRequests(prod.loader)).toEqual([]);
        expect(prod.window.djustErrorOverlay).toBeUndefined();
    });

    it('the deferred-save status stays in core and works with no chunk', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>');
        await until(() => window.djustInitialized, 'init');
        window.dispatchEvent(new window.CustomEvent('djust:error', {
            detail: { error: 'still saving', code: 'state_error', transient: true, view: 'app.V' },
        }));
        expect(window.document.getElementById('djust-save-status').textContent).toBe('still saving');
        window.dispatchEvent(new window.CustomEvent('djust:rendered', { detail: { view: 'app.V' } }));
        expect(window.document.getElementById('djust-save-status')).toBeNull();
        expect(chunkRequests(loader)).toEqual([]);
    });

    it('the strict-styles meta loads dj-style, which applies the values before init', async () => {
        const { window, loader } = page(
            '<div dj-view="app.V"><div id="col" data-dj-style data-dj-style-width="120px"></div></div>',
            { extraHead: '<meta name="djust-styles" content="attrs">' });
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/dj-style.js']);
        expect(window.document.getElementById('col').style.width).toBe('120px');
    });

    it('a dj-viewport list a patch renders loads infinite-scroll and is tracked', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="tab"></div></div>');
        await until(() => window.djustInitialized, 'init');
        // Stubs until the chunk runs: nothing is tracked, so nothing to do.
        expect(window.djust.initInfiniteScroll).toBeUndefined();
        expect(() => window.djust.resetViewport(window.document.body)).not.toThrow();
        const tab = window.document.getElementById('tab');
        tab.innerHTML = '<ul dj-viewport-bottom="more"><li>a</li><li>b</li></ul>';
        window.djust.reinitAfterDOMUpdate(tab);
        await until(() => typeof window.djust.initInfiniteScroll === 'function' &&
            window.djust._infiniteScrollTracked() === 1, 'tracked list');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/infinite-scroll.js']);
    });

    it('a dj-dialog a patch renders open loads the dialog chunk and opens', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="tab"></div></div>');
        await until(() => window.djustInitialized, 'init');
        const tab = window.document.getElementById('tab');
        tab.innerHTML = '<dialog id="dlg" dj-dialog="open">hi</dialog>';
        window.djust.reinitAfterDOMUpdate(tab);
        await until(() => window.document.getElementById('dlg').hasAttribute('open'), 'opened dialog');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/dialog.js']);
    });

    it('the first modal a patch renders returns focus to its opener when keyboard-nav lands late', async () => {
        // JSDOM has no showModal(); this one moves focus into the dialog as browsers do.
        const setup = (w) => {
            w.HTMLDialogElement.prototype.showModal = function () {
                this.setAttribute('open', '');
                const first = this.querySelector('button');
                if (first) first.focus();
            };
        };
        const { window, loader } = page(
            '<div dj-view="app.V"><button id="opener">open</button><div id="tab"></div></div>',
            { hold: ['keyboard-nav'], setup });
        await until(() => window.djustInitialized, 'init');
        // dj-dialog is already loaded (another dialog used it, or an explicit load).
        await window.djust.loadClientChunk('dialog');
        const doc = window.document;
        doc.getElementById('opener').focus();
        const tab = doc.getElementById('tab');
        tab.innerHTML = '<dialog id="dlg" class="dj-modal" dj-dialog="open"><button id="inside">ok</button></dialog>';
        window.djust.reinitAfterDOMUpdate(tab);
        // showModal() takes focus before keyboard-nav exists to see the opener.
        await until(() => doc.activeElement && doc.activeElement.id === 'inside', 'focus in dialog');
        await until(() => chunkRequests(loader).includes('/static/djust/chunks/keyboard-nav.js'), 'keyboard-nav request');
        loader.release('keyboard-nav');
        await until(() => !!window.djust.keyboardNav && window.djust.keyboardNav._dialogStack.length === 1,
            'keyboard-nav tracks the dialog');
        tab.innerHTML = '';
        await until(() => doc.activeElement && doc.activeElement.id === 'opener', 'focus back on the opener');
    });

    it('a dj-remove element a patch inserts is removed at once before transitions loads, then deferred', async () => {
        const { window, loader } = page('<div dj-view="app.V"><ul id="list"></ul></div>', { hold: ['transitions'] });
        await until(() => window.djustInitialized, 'init');
        const list = window.document.getElementById('list');
        list.innerHTML = '<li id="a" dj-remove="fade-out">a</li>';
        window.djust.reinitAfterDOMUpdate(list);
        await until(() => chunkRequests(loader).length === 1, 'transitions request');
        // No dj-remove module yet: a removal goes through, nothing throws.
        expect(window.djust.maybeDeferRemoval).toBeUndefined();
        list.innerHTML = '';
        expect(window.document.getElementById('a')).toBeNull();
        loader.release('transitions');
        await until(() => typeof window.djust.maybeDeferRemoval === 'function', 'transitions chunk');
        list.innerHTML = '<li id="b" dj-remove="fade-out">b</li>';
        const b = window.document.getElementById('b');
        expect(window.djust.maybeDeferRemoval(b)).toBe(true);
        expect(b.isConnected).toBe(true);
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/transitions.js']);
    });

    it('registering a service worker brings the prefetch chunk once the worker controls the page', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>', { swController: true });
        await until(() => window.djustInitialized && !!window.djust._prefetch, 'prefetch chunk');
        expect(typeof window.djust._prefetch.clear).toBe('function');
        expect(chunkRequests(loader).filter((p) => p.includes('prefetch')).length).toBe(1);
        // #4519: state-snapshot lives in the service-worker chunk.
        expect(typeof window.djust._stateSnapshot.lookupStateForUrl).toBe('function');
    });
});

describe('core bundle: the slice-3 chunks (#4519)', () => {
    const CASES = [
        ['js-commands', '<button dj-click=\'[["show",{"to":"#m"}]]\'>open</button>',
            (w) => !w.djust.js._djustStub && !!w.djust._execListener],
        ['local-bindings', '<div data-dj-local=\'{"open":false}\'><p data-dj-local-bind=\'{"hidden":"open"}\'></p></div>',
            (w) => !!w.djust._localBindings],
        ['lazy-hydration', '<div dj-view="app.Widget" dj-lazy="click"></div>',
            (w) => !!w.djust.lazyHydration],
        ['drafts', '<form data-draft-enabled="true" data-draft-key="k"><input name="a" data-draft="true"></form>',
            (w) => !!w.djust._drafts],
        ['widgets', '<div dj-hook="DjustWidget" dj-hook-value-widget="notes"></div>',
            (w) => !w.djust.widgets._djustStub && !!w.djust.hooks.DjustWidget, 'hooks'],
        ['streaming', '<div id="out" dj-stream="feed"></div>',
            (w) => !w.djust.handleStreamMessage._djustStub && typeof w.djust.getActiveStreams === 'function'],
        ['child-view', '<div dj-view="app.Child" data-djust-embedded="c1"></div>',
            (w) => !w.djust.childView._djustStub && !w.djust.stickyPreserve._djustStub],
        ['dj-mutation', '<div dj-mutation="on_change"></div>',
            (w) => !!w.djust.djMutation],
        ['form-polish', '<form dj-no-submit="enter"><input name="q"></form>',
            (w) => !!w.djust.formPolish],
        ['activity', '<div data-djust-activity="tab1"></div>',
            (w) => !!w.djust._activity],
        ['lazy-fill', '<dj-lazy-slot data-id="s1"></dj-lazy-slot>',
            (w) => !w.djust.lazyFill._djustStub],
        ['colocated-hooks', '<script type="djust/hook" data-hook="Hi">hook.mounted = function(){};</script>',
            (w) => typeof w.djust.extractColocatedHooks === 'function' && !!w.djust.hooks.Hi],
        ['sticky-scroll', '<div dj-sticky-scroll></div>',
            (w) => !!w.djust.djStickyScroll],
        ['flash', '<div id="dj-flash-container"></div>',
            (w) => !w.djust.flash._djustStub],
    ];

    for (const [name, markup, ready, ...also] of CASES) {
        it(`${markup.slice(0, 48)} loads the ${name} chunk before init`, async () => {
            const { window, loader } = page(`<div dj-view="app.V">${markup}</div>`);
            await until(() => window.djustInitialized, 'init');
            expect(chunkRequests(loader)).toEqual(
                [name, ...also].map((n) => `/static/djust/chunks/${n}.js`));
            expect(ready(window)).toBe(true);
        });
    }

    it('dj-audio loads the audio chunk and resolves audio.js/audio.css beside client-core, not under chunks/', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div dj-audio="{}"></div></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/audio.js']);
        await until(() => !!window.document.querySelector('link[rel="stylesheet"]'), 'audio css');
        const link = window.document.querySelector('link[rel="stylesheet"]');
        expect(new URL(link.href).pathname).toBe('/static/djust/audio.css');
        const scripts = [...window.document.querySelectorAll('script')].map((s) => s.src);
        expect(scripts.some((s) => s.endsWith('/static/djust/audio.js'))).toBe(true);
        expect(scripts.some((s) => s.includes('/chunks/audio.js.'))).toBe(false);
    });

    it('djust.js.show().exec() loads js-commands on demand and runs the chain', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="modal" style="display:none">hi</div></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual([]);
        expect(window.djust.js._djustStub).toBe(true);
        await window.djust.js.show('#modal').addClass('open', { to: '#modal' }).exec();
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/js-commands.js']);
        expect(window.djust.js._djustStub).toBeUndefined();
        const modal = window.document.getElementById('modal');
        expect(modal.style.display).toBe('');
        expect(modal.classList.contains('open')).toBe(true);
    });

    it('an optimistic chain on dj-submit preloads what it runs on (#4524)', async () => {
        const chain = JSON.stringify([['optimistic_append', { to: '#list', from_input: '#t' }], ['push', { event: 'add' }]]);
        const { window, loader } = page(`<div dj-view="app.V"><ul id="list"></ul><form dj-submit='${chain}'><input id="t" name="title"></form></div>`);
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader).sort()).toEqual([
            '/static/djust/chunks/js-commands.js', '/static/djust/chunks/local-bindings.js']);
        expect(typeof window.djust._localBindings.optimisticInsert).toBe('function');
    });

    it('an optimistic chain built in code loads both chunks and keeps the form values (#4524)', async () => {
        const { window, loader } = page('<div dj-view="app.V"><ul id="list"></ul><input id="t" value="Milk"></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual([]);
        const sent = [];
        window.djust.handleEvent = (event, params) => { sent.push([event, params.title]); };
        const ops = window.djust.js.optimisticAppend('#list', { from_input: '#t' }).push('add').ops;
        const run = window.djust.js._tryExecuteAttribute(JSON.stringify(ops), window.document.body, { formFields: { title: 'Milk' } });
        await until(() => window.document.querySelector('#list li'), 'optimistic row');
        expect(window.document.querySelector('#list li').textContent).toBe('Milk');
        await run;
        expect(chunkRequests(loader).sort()).toEqual([
            '/static/djust/chunks/js-commands.js', '/static/djust/chunks/local-bindings.js']);
    });

    it('djust:exec push event loads js-commands and executes held ops', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="box"></div></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual([]);
        const ws = window.djust.liveViewInstance;
        await ws.handleMessage({
            type: 'render',
            effects: [{ kind: 'push_event', event: 'djust:exec', payload: { ops: [['add_class', { names: 'ran', to: '#box' }]] } }],
        });
        await until(() => window.document.getElementById('box').classList.contains('ran'), 'djust:exec ran');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/js-commands.js']);
    });

    it('handleStreamMessage queues frames while streaming loads and replays them in FIFO order', async () => {
        const { window, loader } = page('<div dj-view="app.V"><div id="out"></div></div>', { hold: ['streaming'] });
        await until(() => window.djustInitialized, 'init');
        window.djust.handleStreamMessage({ type: 'stream', stream: 'chat', ops: [{ op: 'append', target: '#out', html: '<span>1</span>' }] });
        window.djust.handleStreamMessage({ type: 'stream', stream: 'chat', ops: [{ op: 'append', target: '#out', html: '<span>2</span>' }] });
        await until(() => chunkRequests(loader).length === 1, 'streaming request');
        loader.release('streaming');
        await until(() => window.document.getElementById('out').textContent === '12', 'replayed stream');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/streaming.js']);
    });

    it('djust.call() loads server-functions on demand', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual([]);
        await expect(window.djust.call('', '')).rejects.toThrow(/requires \(viewSlug, funcName\)/);
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/server-functions.js']);
    });

    it('djust.djLayout.applyLayout() loads dj-layout on demand', async () => {
        const { window, loader } = page('<div dj-view="app.V"><span id="keep">ok</span></div>');
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual([]);
        await window.djust.djLayout.applyLayout({
            path: 'alt.html',
            html: '<html><body><main class="alt"><div dj-root></div></main></body></html>',
        });
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/dj-layout.js']);
        expect(window.document.querySelector('main.alt #keep').textContent).toBe('ok');
    });

    it('flash stub skips loading when no #dj-flash-container is present; activityVisible defaults true', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>');
        await until(() => window.djustInitialized, 'init');
        expect(window.djust.activityVisible('anything')).toBe(true);
        window.djust.flash.handleFlash({ action: 'put', level: 'info', message: 'hi' });
        await new Promise((r) => setTimeout(r, 30));
        expect(chunkRequests(loader)).toEqual([]);
    });

    it('DEBUG error-overlay chunk also includes HVR indicator', async () => {
        const { window, loader } = page('<div dj-view="app.V"></div>', {
            extraHead: '<script nonce="' + NONCE + '">window.DEBUG_MODE = true;</script>',
        });
        await until(() => window.djustInitialized, 'init');
        expect(chunkRequests(loader)).toEqual(['/static/djust/chunks/error-overlay.js']);
        expect(typeof window.djust.hvr.showIndicator).toBe('function');
    });
});

describe('core bundle: hooks, dj-model, dj-loading and navigation (#4526)', () => {
    const AUTO = '<meta name="djust-auto-navigate" content="1">';
    const LOADED = {
        'hooks': (w) => w.djust._activeHooks instanceof w.Map,
        'model-binding': (w) => !!w.djust._modelBinding,
        'loading-states': (w) => typeof w.djust.globalLoadingManager.register === 'function',
        'navigation': (w) => !w.djust.navigation._djustStub,
    };
    for (const [name, markup, extraHead = ''] of [
        ['hooks', '<div dj-hook="Chart"></div>'],
        ['model-binding', '<input dj-model="q">'],
        ['model-binding', '<input dj-model.lazy="q">'],
        ['model-binding', '<div contenteditable dj-model.debounce-300="q"></div>'],
        ['loading-states', '<p dj-loading="save">Saving</p>'],
        ['loading-states', '<button dj-click="save" dj-loading.class="busy">Save</button>'],
        ['navigation', '<a dj-navigate="/b/" href="/b/">b</a>'],
        ['navigation', '<a dj-patch="?p=2">2</a>'],
        ['navigation', '<a href="/b/">b</a>', AUTO],
    ]) {
        it(`${markup}${extraHead && ' under auto_navigate'} loads ${name} before init`, async () => {
            const { window, loader } = page(`<div dj-view="app.V">${markup}</div>`, { extraHead });
            await until(() => window.djustInitialized, 'init');
            expect(chunkRequests(loader)).toEqual([`/static/djust/chunks/${name}.js`]);
            expect(LOADED[name](window)).toBe(true);
        });
    }

    it('plain links without auto_navigate, and auto_navigate without links, load nothing', async () => {
        for (const [body, extraHead] of [['<a href="/b/">b</a>', ''], ['', AUTO]]) {
            const { window, loader } = page(`<div dj-view="app.V">${body}</div>`, { extraHead });
            await until(() => window.djustInitialized, 'init');
            expect(chunkRequests(loader)).toEqual([]);
        }
    });

    // A page with none of the features; then a patch puts `html` in it.
    async function patched(html, options) {
        const env = page('<div dj-view="app.V"><div id="tab"></div></div>', options);
        await until(() => env.window.djustInitialized, 'init');
        expect(chunkRequests(env.loader)).toEqual([]);
        const tab = env.window.document.getElementById('tab');
        tab.innerHTML = html;
        env.patch = () => env.window.djust.reinitAfterDOMUpdate(tab);
        return env;
    }

    it('a push event sent with the first hook waits until the hook is mounted', async () => {
        const { window, loader, patch } = await patched('<div id="h" dj-hook="Chart"></div>', { hold: ['hooks'] });
        const got = [];
        window.djust.hooks = { Chart: {
            mounted() { got.push('mounted'); this.handleEvent('points', (p) => got.push(p.n)); },
            disconnected() { got.push('disconnected'); },
        } };
        window.djust.notifyHooksDisconnected();
        patch();
        for (const n of [1, 2]) {
            await window.djust.liveViewInstance.handleMessage({
                type: 'render', effects: [{ kind: 'push_event', event: 'points', payload: { n } }],
            });
        }
        expect(got).toEqual([]);
        loader.release('hooks');
        await until(() => got.length >= 4, 'hook events');
        expect(got).toEqual(['mounted', 'disconnected', 1, 2]);
        expect(window.djust.getHook('#h').el.id).toBe('h');
    });

    it('a hook and the chunk that defines another one: nothing is reported missing', async () => {
        const { window, loader, patch } = await patched(
            '<div id="co" dj-hook="CursorOverlay"><textarea></textarea></div><div id="h" dj-hook="Mine"></div>',
            { hold: ['cursor-overlay'] });
        const warnings = [];
        window.console.warn = (...a) => warnings.push(a.join(' '));
        window.djust.hooks = { Mine: {} };
        patch();
        await until(() => window.djust._activeHooks, 'hooks chunk');
        expect(window.djust.getHook('#h')).toBe(null);
        loader.release('cursor-overlay');
        await until(() => window.djust.getHook('#co') && window.djust.getHook('#h'), 'both hooks');
        expect(warnings).toEqual([]);
    });

    it('the other hooks are mounted when a defining chunk fails', async () => {
        const { window, patch } = await patched(
            '<div dj-hook="CursorOverlay"><textarea></textarea></div><div id="h" dj-hook="Mine"></div>',
            { chunkMap: {
                'cursor-overlay': '/nowhere/chunks/missing.js', 'hooks': '/static/djust/chunks/hooks.js',
            } });
        window.console.error = window.console.warn = () => {};
        window.djust.hooks = { Mine: {} };
        patch();
        await until(() => window.djust.getHook('#h'), 'hook');
    });

    it('the first dj-model field a patch renders is bound', async () => {
        const { window, patch } = await patched('<input dj-model="q">');
        const sent = [];
        window.djust.liveViewInstance = { sendEvent: (name, params) => sent.push([name, params]) };
        patch();
        const input = window.document.querySelector('input');
        await until(() => input._djustModelBound, 'binding');
        input.value = 'abc';
        input.dispatchEvent(new window.Event('input', { bubbles: true }));
        expect(JSON.parse(JSON.stringify(sent))).toEqual([['update_model', { field: 'q', value: 'abc' }]]);
    });

    it('an app that adds its own dj-model markup can ask for the binding', async () => {
        const { window } = await patched('<input dj-model="q">');
        window.djust.bindModelElements();
        await until(() => window.document.querySelector('input')._djustModelBound, 'binding');
    });

    it('a button sent while dj-loading loads shows its state and is enabled again', async () => {
        const { window, loader, patch } = await patched(
            '<button dj-click="save" dj-loading.disable>Save</button><p id="p" dj-loading="save">Saving</p>',
            { hold: ['loading-states'] });
        const button = window.document.querySelector('button');
        const shown = () => window.document.getElementById('p').style.display;
        patch();
        const manager = window.djust.globalLoadingManager;
        manager.startLoading('save', button);
        expect(button.disabled).toBe(true);
        expect(window.document.body.classList.contains('djust-global-loading')).toBe(true);
        loader.release('loading-states');
        await until(() => manager.register && shown() === 'block', 'indicator');
        manager.stopLoading('save', button);
        expect(button.disabled).toBe(false);
        expect(shown()).toBe('none');
    });

    it('a live_patch from the server on a page without links changes the URL', async () => {
        const { window } = await patched('');
        window.djust.navigation.handleNavigation({ action: 'live_patch', params: { page: 2 } });
        await until(() => window.location.search === '?page=2', 'URL');
    });

    it('a live_redirect still goes there when the chunk does not load', async () => {
        const { window } = await patched('', { chunkMap: { navigation: '/nowhere/chunks/missing.js' } });
        window.console.error = () => {};
        const asked = [];
        window.djust.safeNavigationTarget = (url) => { asked.push(url); return null; };
        window.djust.navigation.handleNavigation({
            action: 'live_redirect', path: '/b/?a=1', params: { tag: ['x', 'y'], none: null },
        });
        await until(() => asked.length, 'navigation');
        expect(asked).toEqual(['http://localhost/b/?a=1&tag=x&tag=y']);
    });

    it('the back button loads the chunk, which knows the page being left', async () => {
        const { window } = await patched('');
        const seen = [];
        window.document.addEventListener('djust:path-changed', (e) => seen.push(e.detail.pathname));
        window.history.pushState(null, '', '/page/?tab=2');
        window.history.pushState(null, '', '/other/');
        window.dispatchEvent(new window.PopStateEvent('popstate', { state: null }));
        await until(() => !window.djust.navigation._djustStub, 'navigation chunk');
        // The chunk compares with the URL the page was served at, not /other/.
        window.djust.navigation.handleNavigation({ action: 'live_patch', path: '/page/' });
        expect(seen).toEqual([]);
        expect(window.location.pathname).toBe('/page/');
    });
});

describe('full bundle (#4007)', () => {
    it('client.js holds every module and loads no chunk', async () => {
        const items = '<div data-key="1">a</div>';
        const { window, loader } = page(
            `<div dj-view="app.V"><div dj-virtual="x" dj-virtual-item-height="20">${items}</div><input type="file" dj-upload="a"></div>`,
            { bundle: 'client.js' }
        );
        await until(() => window.djustInitialized, 'init');
        expect(window.djust._clientBundle).toBe('full');
        // The private bridge for chunks exists in the core build only.
        expect(window.djust._chunkScope).toBeUndefined();
        expect(chunkRequests(loader)).toEqual([]);
        expect(window.djust.uploads._djustStub).toBeUndefined();
        expect(typeof window.djust.initVirtualLists).toBe('function');
    });

    it('a chunk evaluated beside the full bundle does nothing', async () => {
        const { window } = page('<div dj-view="app.V"></div>', { bundle: 'client.js' });
        await until(() => window.djustInitialized, 'init');
        const before = window.djust._tutorialBubble;
        window.eval(fs.readFileSync(path.join(STATIC, 'chunks/tutorial.js'), 'utf-8'));
        expect(window.djust._tutorialBubble).toBe(before);
    });
});

describe('built chunks (#4007)', () => {
    // Every name a chunk reads must be a browser global or come through
    // window.djust._chunkScope: a chunk runs outside the core IIFE, so a core
    // binding it names directly would be a ReferenceError at run time. This
    // is what catches a module edit that starts using a new core helper
    // without importing it.
    const { window } = new JSDOM('', { url: 'http://localhost/' });
    const browserGlobals = {};
    for (let o = window; o; o = Object.getPrototypeOf(o)) {
        for (const k of Object.getOwnPropertyNames(o)) browserGlobals[k] = 'readonly';
    }
    for (const k of Object.getOwnPropertyNames(globalThis)) browserGlobals[k] = 'readonly';
    // Browser APIs JSDOM does not implement.
    for (const k of ['indexedDB', 'IDBKeyRange', 'caches', 'DataTransfer', 'matchMedia',
        'IntersectionObserver', 'requestIdleCallback', 'requestAnimationFrame', 'EventSource',
        // window.djLog, set by 00-namespace.ts.
        'djLog']) browserGlobals[k] = 'readonly';

    const core = fs.readFileSync(path.join(STATIC, 'client-core.js'), 'utf-8');
    const scopeBlock = core.slice(core.indexOf('window.djust._chunkScope = Object.freeze({'));
    const scopeNames = new Set(
        [...scopeBlock.slice(0, scopeBlock.indexOf('});')).matchAll(/^\s+(?:get\s+)?(\w+)\s*[:(]/gm)].map((m) => m[1])
    );

    for (const name of CHUNKS) {
        for (const variant of [`${name}.js`, `${name}.min.js`]) {
            it(`chunks/${variant} has no free core identifiers`, () => {
                const code = fs.readFileSync(path.join(STATIC, 'chunks', variant), 'utf-8');
                const messages = new Linter().verify(code, {
                    languageOptions: { ecmaVersion: 2022, sourceType: 'script', globals: browserGlobals },
                    rules: { 'no-undef': 'error' },
                });
                expect(messages.filter((m) => m.ruleId === 'no-undef' || m.fatal)
                    .map((m) => m.line + ': ' + m.message)).toEqual([]);
                for (const m of code.matchAll(/__djScope\.(\w+)/g)) {
                    expect(scopeNames.has(m[1]), `${m[1]} missing from _chunkScope`).toBe(true);
                }
            });
        }
    }

    it('_chunkScope holds what the chunks import from the core, and nothing else', () => {
        const src = path.join(STATIC, 'src');
        const sizes = JSON.parse(fs.readFileSync(path.join(STATIC, 'client-sizes.json'), 'utf-8'));
        const wanted = new Set();
        for (const { modules } of Object.values(sizes.chunks)) {
            const own = modules.split(' ');
            for (const module of own) {
                for (const i of clientImports(path.join(src, module))) if (!own.includes(i.from)) wanted.add(i.name);
            }
        }
        expect([...scopeNames].sort()).toEqual([...wanted].sort());
    });

    it('the core bundle omits the chunked modules and the full bundle keeps them', () => {
        const full = fs.readFileSync(path.join(STATIC, 'client.js'), 'utf-8');
        for (const marker of ['setConfigs: setUploadConfigs', 'window.djust.initVirtualLists = initVirtualLists',
            'window.djust.hooks.CursorOverlay =', 'window.djust._tutorialBubble =',
            'globalThis.djust._sw = {',
            // #4320
            'document._djustComponentBehaviors = true', 'globalThis.djust.keyboardNav = {',
            'window.djustErrorOverlay = {', 'globalThis.djust.djStyle = {', 'globalThis.djust.flip = {',
            'globalThis.djust.maybeDeferRemoval = maybeDeferRemoval', 'globalThis.djust.djTransitionGroup = {',
            'window.djust.initInfiniteScroll = initInfiniteScroll', 'window.djust._intentPrefetch = {',
            'globalThis.djust.djTrackStatic = {', 'globalThis.djust.djDialog = {',
            // #4519
            'globalThis.djust._stateSnapshot = {', 'djust.hvr = { showIndicator: showIndicator }',
            'window.djust._execListener = { handleDjustExec: handleDjustExec }',
            'window.djust.lazyHydration = lazyHydrationManager',
            'class DraftManager {', 'window.djust.widgets = Object.freeze({ register })',
            'window.djust.getActiveStreams = getActiveStreams',
            'handleChildUpdate: handleChildUpdate', 'globalThis.djust.djMutation = {',
            'globalThis.djust.formPolish = {', 'function activityVisible(name)',
            'window.djust.lazyFill = function lazyFill(slotId)',
            'globalThis.djust.extractColocatedHooks = extractAndRegister',
            'function startAudioLoader()', 'globalThis.djust.djStickyScroll = {',
            'const CONTAINER_ID = \'dj-flash-container\'',
            'window.djust.call = call', 'globalThis.djust.djLayout = {',
            // #4526
            'window.djust.mountHooks = mountHooks', 'window.djust._modelBinding = {',
            'Object.assign(globalLoadingManager, _loadingElements)', 'async function handlePopstate(']) {
            expect(full.includes(marker), marker).toBe(true);
            expect(core.includes(marker), marker).toBe(false);
        }
    });

    it('client-sizes.json reports core, full and every chunk', () => {
        const m = JSON.parse(fs.readFileSync(path.join(STATIC, 'client-sizes.json'), 'utf-8'));
        expect(m.core.artifact).toBe('client-core.min.js.gz');
        expect(m.shipped.artifact).toBe('client.min.js.gz');
        expect(Object.keys(m.chunks).sort()).toEqual([...CHUNKS].sort());
        expect(m.core.kb).toBeLessThan(m.shipped.kb);
    });
});
