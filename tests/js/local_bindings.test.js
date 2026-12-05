import { afterEach, describe, expect, it, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'node:fs';

const client = readFileSync('./python/djust/static/djust/client.js', 'utf-8');
let dom;

function setup(html) {
    dom = new JSDOM(`<main dj-root dj-view="test.View" dj-id="0">${html}</main>`, {
        url: 'http://localhost/',
        runScripts: 'outside-only',
    });
    const { window } = dom;
    window.DJUST_USE_WEBSOCKET = false;
    window.fetch = vi.fn();
    window.eval(client);
    window.djust.reinitAfterDOMUpdate();
    return { window, djust: window.djust, get: (id) => window.document.getElementById(id) };
}

afterEach(() => dom?.window.close());

describe('browser-local bindings', () => {
    it('changes only sinks for the declared key in the nearest scope', async () => {
        const { djust, get, window } = setup(`
            <section id="outer" data-dj-local='{"open":false,"tab":"overview"}'>
                <button id="toggle" data-dj-local-bind='{"aria-expanded":"open"}'></button>
                <p id="panel" data-dj-local-bind='{"hidden":["not","open"]}' hidden></p>
                <p id="invalid" data-dj-local-bind='{"style":"open","aria-pressed":"missing"}'></p>
                <p id="ignored" dj-ignore-attrs="aria-expanded"
                   data-dj-local-bind='{"aria-expanded":"open"}' aria-expanded="server"></p>
                <p id="activity" data-djust-activity="report"
                   data-dj-local-bind='{"hidden":"open"}'></p>
                <section data-dj-local="invalid">
                    <button id="shadowed" data-dj-local-bind='{"aria-pressed":"open"}'></button>
                </section>
                <section dj-view="test.Child">
                    <button id="child" data-dj-local-bind='{"aria-pressed":"open"}'></button>
                </section>
                <section data-dj-local='{"open":false}'>
                    <button id="inner" data-dj-local-bind='{"aria-pressed":"open"}'></button>
                </section>
            </section>`);
        await djust.js.setLocal('open', 'wrong type').exec(get('toggle'));
        await djust.js.toggleLocal('tab').exec(get('toggle'));
        await djust.js.toggleLocal('open').exec(get('shadowed'));
        await djust.js.toggleLocal('open').exec(get('child'));
        expect(get('toggle').getAttribute('aria-expanded')).toBe('false');

        await djust.js.toggleLocal('open').exec(get('toggle'));
        expect(get('toggle').getAttribute('aria-expanded')).toBe('true');
        expect(get('panel').hidden).toBe(false);
        expect(get('inner').getAttribute('aria-pressed')).toBe('false');
        expect(get('shadowed').hasAttribute('aria-pressed')).toBe(false);
        expect(get('child').hasAttribute('aria-pressed')).toBe(false);
        expect(get('invalid').hasAttribute('style')).toBe(false);
        expect(get('invalid').hasAttribute('aria-pressed')).toBe(false);
        expect(get('ignored').getAttribute('aria-expanded')).toBe('server');
        expect(get('activity').hidden).toBe(false);
        expect(window.fetch).not.toHaveBeenCalled();
    });

    it('applies to inserted targets and restores the latest patch fallback on binding removal', async () => {
        const { djust, get } = setup(`
            <section dj-id="1" data-dj-local='{"open":false}'>
                <button dj-id="2" id="toggle" aria-expanded="false"
                        data-dj-local-bind='{"aria-expanded":"open"}'></button>
            </section>`);
        const patch = (ops) => djust.applyPatches(ops, null, null, {});
        await djust.js.toggleLocal('open').exec(get('toggle'));
        expect(await patch([
            { type: 'SetAttr', path: [0, 0], d: '2', key: 'aria-expanded', value: 'true' },
            { type: 'InsertChild', path: [0], d: '1', index: 1, node: {
                tag: 'p', attrs: { id: 'new', hidden: '', 'data-dj-local-bind': '{"hidden":["not","open"]}' },
                children: [],
            } },
        ])).toBe(true);
        expect(get('new').hidden).toBe(false);
        await djust.js.toggleLocal('open').exec(get('toggle'));
        expect(get('toggle').getAttribute('aria-expanded')).toBe('false');
        expect(await patch([
            { type: 'RemoveAttr', path: [0, 0], d: '2', key: 'data-dj-local-bind' },
        ])).toBe(true);
        expect(get('toggle').getAttribute('aria-expanded')).toBe('true');
        expect(get('new').hidden).toBe(true);
    });

    it('keeps local state across morphs and reseeds only when the declaration changes', async () => {
        const { djust, get, window } = setup(`
            <section id="scope" data-dj-local='{"open":false,"tab":"overview"}'>
                <button id="toggle" aria-expanded="false"
                        data-dj-local-bind='{"aria-expanded":"open"}'></button>
                <p id="panel" data-dj-local-bind='{"hidden":["ne","tab","details"]}' hidden></p>
            </section>`);
        const section = get('scope');
        const desired = section.cloneNode(true);
        desired.setAttribute('data-dj-local', '{"tab":"overview", "open":false}');
        await djust.js.toggleLocal('open').setLocal('tab', 'details').exec(get('toggle'));
        djust.morphElement(section, desired);
        djust.reinitAfterDOMUpdate();
        expect(get('toggle').getAttribute('aria-expanded')).toBe('true');
        expect(get('panel').hidden).toBe(false);

        window.dispatchEvent(new window.CustomEvent('djust:before-navigate'));
        djust.reinitAfterDOMUpdate();
        expect(get('toggle').getAttribute('aria-expanded')).toBe('false');
        expect(get('panel').hidden).toBe(true);

        desired.setAttribute('data-dj-local', '{"open":true,"tab":"details"}');
        djust.morphElement(section, desired);
        djust.reinitAfterDOMUpdate();
        expect(get('toggle').getAttribute('aria-expanded')).toBe('true');
        expect(get('panel').hidden).toBe(false);

        desired.querySelector('button').removeAttribute('data-dj-local-bind');
        desired.querySelector('button').removeAttribute('aria-expanded');
        djust.morphElement(section, desired);
        djust.reinitAfterDOMUpdate();
        expect(get('toggle').hasAttribute('aria-expanded')).toBe(false);
    });
});
