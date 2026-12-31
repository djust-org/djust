/**
 * GA-11 (#4525): Browser-side reception of out-of-order streaming @island
 * fill envelopes via 50-lazy-fill.js (window.djust.lazyFill).
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'node:fs';

const client = readFileSync('./python/djust/static/djust/client.js', 'utf-8');
let dom;

function setup(bodyHtml) {
    dom = new JSDOM(
        `<!DOCTYPE html><html><body><div dj-root dj-view="app.Dashboard">${bodyHtml}</div></body></html>`,
        { url: 'http://localhost/', runScripts: 'dangerously' }
    );
    const { window } = dom;
    window.console = { log() {}, debug() {}, info() {}, warn() {}, error() {} };
    window.DJUST_USE_WEBSOCKET = false;
    window.eval(client);
    return { window, document: window.document };
}

afterEach(() => {
    dom?.window.close();
});

describe('streaming @island out-of-order fill via lazyFill (#4525)', () => {
    it('replaces streaming island slots in arrival order and calls djustReinit', () => {
        const { window, document } = setup(
            '<dj-lazy-slot data-id="island-slow_box" data-trigger="flush">' +
                '<div data-djust-island="slow_box"><p class="wait">Loading slow...</p></div>' +
            '</dj-lazy-slot>' +
            '<dj-lazy-slot data-id="island-fast_box" data-trigger="flush">' +
                '<div data-djust-island="fast_box"><p class="wait">Loading fast...</p></div>' +
            '</dj-lazy-slot>'
        );

        const reinit = vi.fn();
        window.djustReinit = reinit;

        // Fast island chunk arrives FIRST (out of order)
        const fastTpl = document.createElement('template');
        fastTpl.id = 'djl-fill-island-fast_box';
        fastTpl.setAttribute('data-target', 'island-fast_box');
        fastTpl.setAttribute('data-status', 'ok');
        fastTpl.innerHTML = '<div data-djust-island="fast_box"><section>fast:2</section></div>';
        document.body.appendChild(fastTpl);

        window.djust.lazyFill('island-fast_box');

        expect(document.querySelector('dj-lazy-slot[data-id="island-fast_box"]')).toBeNull();
        expect(document.querySelector('[data-djust-island="fast_box"]').textContent).toBe('fast:2');
        // Slow island still shows its placeholder!
        expect(document.querySelector('dj-lazy-slot[data-id="island-slow_box"]')).not.toBeNull();
        expect(document.querySelector('[data-djust-island="slow_box"]').textContent).toBe('Loading slow...');
        expect(reinit).toHaveBeenCalledTimes(1);

        // Slow island chunk arrives SECOND
        const slowTpl = document.createElement('template');
        slowTpl.id = 'djl-fill-island-slow_box';
        slowTpl.setAttribute('data-target', 'island-slow_box');
        slowTpl.setAttribute('data-status', 'ok');
        slowTpl.innerHTML = '<div data-djust-island="slow_box"><section>slow:1</section></div>';
        document.body.appendChild(slowTpl);

        window.djust.lazyFill('island-slow_box');

        expect(document.querySelector('dj-lazy-slot[data-id="island-slow_box"]')).toBeNull();
        expect(document.querySelector('[data-djust-island="slow_box"]').textContent).toBe('slow:1');
        expect(reinit).toHaveBeenCalledTimes(2);
    });

    it('wraps timeout/error streaming island fills in <dj-error aria-live="polite">', () => {
        const { window, document } = setup(
            '<dj-lazy-slot data-id="island-timeout_box" data-trigger="flush">' +
                '<div data-djust-island="timeout_box"><div aria-busy="true"></div></div>' +
            '</dj-lazy-slot>'
        );

        const tpl = document.createElement('template');
        tpl.id = 'djl-fill-island-timeout_box';
        tpl.setAttribute('data-target', 'island-timeout_box');
        tpl.setAttribute('data-status', 'timeout');
        tpl.innerHTML = 'Island timeout_box timed out.';
        document.body.appendChild(tpl);

        window.djust.lazyFill('island-timeout_box');

        const err = document.querySelector('dj-error[aria-live="polite"]');
        expect(err).not.toBeNull();
        expect(err.textContent).toContain('timed out');
    });
});
