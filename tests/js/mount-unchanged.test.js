/**
 * The first socket mount names the render the page GET delivered, and a mount
 * answered "unchanged" leaves the DOM alone, with the ids patches address.
 */
import { describe, it, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import { readFileSync } from 'fs';

const client = readFileSync('./python/djust/static/djust/client.js', 'utf8');
const DIGEST = 'A'.repeat(22);
const rows = Array.from({ length: 70 }, (_, i) => `<li id="r${i}">row ${i}</li>`).join('');
const page = `<ul>${rows}</ul><input id="t" name="t" value="">`;

function setup({ html = page, shape, body = false } = {}) {
    const root = body
        ? `<body dj-root dj-view="test.Page">${html}</body>`
        : `<body><div dj-root dj-view="test.Page">${html}</div></body>`;
    const dom = new JSDOM(`<!doctype html><html><head></head>${root}</html>`, {
        runScripts: 'dangerously', url: 'http://localhost/',
    });
    const w = dom.window;
    w.DJUST_USE_WEBSOCKET = false;
    w.WebSocket = class { static OPEN = 1; };
    w.eval(client);
    const container = w.document.querySelector('[dj-root]');
    const meta = w.document.createElement('meta');
    meta.name = 'djust-render-digest';
    meta.content = `${DIGEST}.${shape || w.djust.domShape(container)}`;
    w.document.head.appendChild(meta);
    const socket = new w.djust.LiveViewWebSocket();
    const sent = [];
    socket.ws = { readyState: 1, send: (raw) => sent.push(JSON.parse(raw)), close() {} };
    const mount = () => {
        socket.skipMountHtml = true;
        socket.mount('test.Page', {}, { primary: true });
        return sent.filter((f) => f.type === 'mount').pop();
    };
    return { dom, w, container, meta, socket, mount };
}

describe('first mount of a page the GET rendered', () => {
    it('echoes the token and writes the ids of a fresh render', () => {
        const { dom, container, meta, mount } = setup();
        const frame = mount();
        expect(frame.render_digest).toBe(meta.content);
        expect(frame.render_elements).toBe(72); // ul, 70 li, input
        const ids = [...container.querySelectorAll('*')].map((el) => el.getAttribute('dj-id'));
        expect(ids.slice(0, 3)).toEqual(['1', '2', '3']);
        // The alphabet and carry of to_base62 (crates/djust_vdom/src/lib.rs).
        expect([ids[9], ids[35], ids[60], ids[61], ids[71]]).toEqual(['a', 'A', 'Z', '10', '1a']);
        dom.window.close();
    });

    it('keeps the DOM and what was typed when the answer is unchanged', async () => {
        const { dom, w, container, socket, mount } = setup();
        mount();
        const first = container.querySelector('li');
        w.document.querySelector('#t').value = 'typed';
        await socket.handleMessage({
            type: 'mount', view: 'test.Page', version: 1, has_ids: true, unchanged: true,
        });
        expect(container.querySelector('li')).toBe(first);
        expect(w.document.querySelector('#t').value).toBe('typed');
        expect(container.querySelectorAll('[dj-id]')).toHaveLength(72);
        expect(socket.skipMountHtml).toBe(false);
        dom.window.close();
    });

    it('applies the HTML of a server that sends it, ids included', async () => {
        const { dom, container, socket, mount } = setup();
        mount();
        await socket.handleMessage({
            type: 'mount', view: 'test.Page', version: 1, has_ids: true,
            html: '<ul dj-id="1"><li dj-id="2" id="new">new</li><li dj-id="3" id="r0">row 0</li></ul>',
        });
        expect(container.querySelector('#r0').getAttribute('dj-id')).toBe('3');
        expect(container.querySelectorAll('li')).toHaveLength(2);
        dom.window.close();
    });

    it('sends no token, and writes no id, when the DOM is not that render', () => {
        const { dom, container, mount } = setup();
        container.querySelector('li').textContent = 'changed by a script';
        const frame = mount();
        expect(frame).not.toHaveProperty('render_digest');
        expect(container.querySelector('[dj-id]')).toBeNull();
        dom.window.close();
    });

    it('sends no token on a reconnect or from a body root', () => {
        const again = setup();
        again.w.djust._isReconnect = true;
        expect(again.mount()).not.toHaveProperty('render_digest');
        again.dom.window.close();
        const body = setup({ body: true });
        expect(body.mount()).not.toHaveProperty('render_digest');
        body.dom.window.close();
    });
});
