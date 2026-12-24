/**
 * Going back is not a connection error.
 *
 * A page is only eligible for the browser's back/forward cache with no open
 * WebSocket, so the browser closes ours on the way out and reports the close
 * as a connection failure. The console then showed "[LiveView] WebSocket
 * error" followed by a backoff, which reads as a broken page for what is an
 * ordinary back navigation — the socket reconnects and the view remounts.
 *
 * So: stay quiet while the page is cached, and reconnect at once on restore
 * rather than serving out an exponential delay the page never earned.
 */

import { describe, it, expect, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

function createDom(setup = '') {
    const dom = new JSDOM(
        `<!DOCTYPE html><html><head></head><body>
           <div dj-view="test.views.TestView" dj-root><span>content</span></div>
         </body></html>`,
        { runScripts: 'dangerously', url: 'http://localhost/' },
    );

    dom.window.eval(`
        window.WebSocket = class {
            static CONNECTING = 0;
            static OPEN = 1;
            static CLOSING = 2;
            static CLOSED = 3;
            constructor() {
                this.readyState = 1;
                this.onopen = null; this.onclose = null;
                this.onmessage = null; this.onerror = null;
            }
            send() {}
            close() {}
        };
        window.location.reload = function() {};
    `);
    dom.window.eval(setup);
    dom.window.eval(clientCode);
    return dom;
}

function pageEvent(dom, type, persisted) {
    const event = new dom.window.Event(type);
    Object.defineProperty(event, 'persisted', { value: persisted });
    dom.window.dispatchEvent(event);
}

describe('Back/forward cache', () => {
    it('a socket closed by the cache is not logged as an error', () => {
        const dom = createDom();
        const ws = new dom.window.djust.LiveViewWebSocket();
        ws.connect('ws://localhost/ws/live/');
        const spy = vi.spyOn(dom.window.console, 'error').mockImplementation(() => {});

        pageEvent(dom, 'pagehide', true);
        ws.ws.onerror(new dom.window.Event('error'));

        expect(spy).not.toHaveBeenCalled();
    });

    it('an ordinary socket error is still reported', () => {
        const dom = createDom();
        const ws = new dom.window.djust.LiveViewWebSocket();
        ws.connect('ws://localhost/ws/live/');
        const spy = vi.spyOn(dom.window.console, 'error').mockImplementation(() => {});

        ws.ws.onerror(new dom.window.Event('error'));

        expect(spy).toHaveBeenCalled();
    });

    it('a page that was never cached does not set the flag', () => {
        const dom = createDom();
        pageEvent(dom, 'pagehide', false);
        expect(dom.window.djust._inBackForwardCache).toBeFalsy();
    });

    it('stays quiet for the close the browser delivers after the restore', () => {
        // The browser does not dispatch the close while the page is frozen.
        // It arrives on the restored page, right after `pageshow`, which is
        // why the suppression cannot end inside that handler.
        const dom = createDom();
        const ws = new dom.window.djust.LiveViewWebSocket();
        ws.connect('ws://localhost/ws/live/');
        const spy = vi.spyOn(dom.window.console, 'error').mockImplementation(() => {});

        pageEvent(dom, 'pagehide', true);
        pageEvent(dom, 'pageshow', true);
        ws.ws.onerror(new dom.window.Event('error'));

        expect(spy).not.toHaveBeenCalled();
    });

    it('a socket still reading OPEN at restore is not treated as healthy', () => {
        // The browser closes the socket to make the page eligible but does
        // not dispatch the close until after `pageshow`, so `readyState`
        // still reads OPEN at that moment. Believing it ended the
        // suppression one tick before the error arrived.
        const dom = createDom();
        const ws = new dom.window.djust.LiveViewWebSocket();
        ws.connect('ws://localhost/ws/live/');
        ws.ws.readyState = dom.window.WebSocket.OPEN;
        const spy = vi.spyOn(dom.window.console, 'error').mockImplementation(() => {});

        pageEvent(dom, 'pagehide', true);
        pageEvent(dom, 'pageshow', true);
        ws.ws.onerror(new dom.window.Event('error'));

        expect(spy).not.toHaveBeenCalled();
    });

    it('reports errors again once the replacement socket is up', () => {
        const dom = createDom();
        pageEvent(dom, 'pagehide', true);
        pageEvent(dom, 'pageshow', true);
        expect(dom.window.djust._inBackForwardCache).toBe(true);

        dom.window.document.dispatchEvent(
            new dom.window.CustomEvent('djust:ws-reconnected'),
        );

        expect(dom.window.djust._inBackForwardCache).toBe(false);
    });

    it('a reconnect that never lands cannot suppress errors for good', async () => {
        const dom = createDom();
        pageEvent(dom, 'pagehide', true);
        pageEvent(dom, 'pageshow', true);
        expect(dom.window.djust._inBackForwardCache).toBe(true);

        await new Promise((resolve) => setTimeout(resolve, 1600));

        expect(dom.window.djust._inBackForwardCache).toBe(false);
    });

    it('a page that was never cached reports errors immediately', () => {
        const dom = createDom();
        const ws = new dom.window.djust.LiveViewWebSocket();
        ws.connect('ws://localhost/ws/live/');
        const spy = vi.spyOn(dom.window.console, 'error').mockImplementation(() => {});

        pageEvent(dom, 'pageshow', false);
        ws.ws.onerror(new dom.window.Event('error'));

        expect(spy).toHaveBeenCalled();
    });

    it('a restored SSE page opens a new stream for its own view and URL', async () => {
        const dom = createDom(`
            window._streams = [];
            window.EventSource = class {
                static CONNECTING = 0; static OPEN = 1; static CLOSED = 2;
                constructor(url) { this.url = url; this.readyState = 0; window._streams.push(this); }
                close() { this.readyState = 2; }
            };
            window.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
            window.history.replaceState({}, '', '/list/?page=2');
            window.DJUST_USE_WEBSOCKET = false;
        `);
        const { window } = dom;
        await new Promise(resolve => setTimeout(resolve, 20));
        expect(window._streams).toHaveLength(1);
        window._streams[0].readyState = 1;
        window._streams[0].onopen();

        pageEvent(dom, 'pagehide', true);
        pageEvent(dom, 'pageshow', true);
        await new Promise(resolve => setTimeout(resolve, 20));

        expect(window._streams).toHaveLength(2);
        expect(window._streams[0].readyState).toBe(window.EventSource.CLOSED);
        const query = new URL(window._streams[1].url, 'http://localhost').searchParams;
        expect(query.get('view')).toBe('test.views.TestView');
        expect(query.get('page')).toBe('2');
        window._streams[1].onopen();
        expect(window.djust._isReconnect).toBe(true);
    });
});
