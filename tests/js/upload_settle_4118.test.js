/**
 * #4118 — the browser hears why an upload stopped, and uploadFile() settles.
 *
 * Drives the real client (client.js) in JSDOM against a mock socket:
 *  - the view's cancel_upload() arrives as the `djust:upload_progress` push
 *    event: the pending uploadFile() promise rejects with the server's reason
 *    and no more chunks (nor a complete frame) are sent;
 *  - an `upload_progress` with status `cancelled` (a timeout) settles it too;
 *  - an `error` carries the server's message (an UploadError refusal) into the
 *    rejection and into the `djust:upload:progress` detail.
 */

import { describe, it, expect } from 'vitest';
import { PROTOCOL } from './_helpers.js';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const clientCode = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

const FRAME_CHUNK = 0x01;
const FRAME_COMPLETE = 0x02;

function createPage() {
    const dom = new JSDOM(
        '<!DOCTYPE html><html><body><div id="page" dj-view="app.Page" dj-root>' +
        '<p>page</p><input type="file" id="files" dj-upload="doc" multiple></div></body></html>',
        { url: 'http://localhost/', runScripts: 'dangerously', pretendToBeVisual: true }
    );
    const win = dom.window;
    if (!win.CSS) win.CSS = {};
    if (!win.CSS.escape) win.CSS.escape = (v) => String(v).replace(/([^\w-])/g, '\\$1');
    const sockets = [];
    win.WebSocket = class MockWebSocket {
        constructor(url) {
            this.url = url;
            this.readyState = 1;
            this.sent = [];
            this.binary = [];
            // Large, so the client paces its chunks with timers and a cancel
            // can land between two of them.
            this.bufferedAmount = 1 << 30;
            sockets.push(this);
            Promise.resolve().then(() => this.onopen && this.onopen({}));
        }
        send(data) {
            if (typeof data === 'string') this.sent.push(JSON.parse(data));
            else this.binary.push(Array.from(new win.Uint8Array(data)));
        }
        close() { this.readyState = 3; }
    };
    win.WebSocket.CONNECTING = 0;
    win.WebSocket.OPEN = 1;
    win.WebSocket.CLOSING = 2;
    win.WebSocket.CLOSED = 3;
    win.console = { log() {}, error() {}, warn() {}, debug() {}, info() {} };
    win.eval(clientCode);
    return { win, sockets };
}

const tick = (ms = 15) => new Promise((resolve) => setTimeout(resolve, ms));

async function startUpload() {
    const page = createPage();
    await tick();
    const socket = page.sockets[0];
    socket.onmessage({ data: JSON.stringify({ type: 'connect', protocol: PROTOCOL, session_id: 's1' }) });
    await tick();
    socket.onmessage({ data: JSON.stringify({
        type: 'mount', view: 'app.Page', version: 1, html: '<p dj-id="1">page</p>', has_ids: true,
    }) });
    await tick();
    page.win.djust.uploads.setConfigs({ doc: { chunk_size: 4, max_file_size: 1000 } });
    const file = new page.win.File(['0123456789abcdef0123'], 'a.txt', { type: 'text/plain' });
    const promise = page.win.djust.uploads.uploadFile(file, 'doc', {});
    const outcome = promise.then(
        (value) => ({ value }),
        (error) => ({ error: error.message }),
    );
    // Until the first chunk is out, however long this machine takes for it.
    for (let i = 0; i < 1000 && chunksSent(socket) === 0; i++) await tick(1);
    const ref = socket.sent.find((f) => f.type === 'upload_register').ref;
    const serve = (frame) => socket.onmessage({ data: JSON.stringify(frame) });
    return { ...page, socket, ref, outcome, serve };
}

const chunksSent = (socket) => socket.binary.filter((b) => b[0] === FRAME_CHUNK).length;
const completeSent = (socket) => socket.binary.some((b) => b[0] === FRAME_COMPLETE);

describe('#4118: the server stopping an upload settles uploadFile()', () => {
    it('rejects on the view\'s cancel (push event) and stops sending chunks', async () => {
        const { win, socket, ref, outcome, serve } = await startUpload();
        const before = chunksSent(socket);
        expect(before).toBeGreaterThan(0);
        expect(before).toBeLessThan(5);
        const events = [];
        win.addEventListener('djust:upload:progress', (e) => events.push(e.detail));

        serve({ type: 'render', effects: [{
            kind: 'push_event',
            event: 'djust:upload_progress',
            payload: { type: 'upload_progress', ref, progress: 0, status: 'cancelled',
                error: 'Upload cancelled by the server.' },
        }] });

        expect(await outcome).toEqual({ error: 'Upload cancelled by the server.' });
        expect(win.djust.uploads.activeUploads.has(ref)).toBe(false);
        expect(events.map((d) => [d.status, d.error])).toEqual([
            ['cancelled', 'Upload cancelled by the server.'],
        ]);
        await tick(120);
        expect(chunksSent(socket)).toBe(before);
        expect(completeSent(socket)).toBe(false);
    });

    it('rejects on a cancelled upload_progress (timeout) with its reason', async () => {
        const { ref, outcome, serve } = await startUpload();
        serve({ type: 'upload_progress', ref, progress: 0, status: 'cancelled',
            error: 'Upload timed out after 30 seconds.' });
        expect(await outcome).toEqual({ error: 'Upload timed out after 30 seconds.' });
    });

    it('a cancelled frame with no reason still settles', async () => {
        const { ref, outcome, serve } = await startUpload();
        serve({ type: 'upload_progress', ref, progress: 0, status: 'cancelled' });
        expect(await outcome).toEqual({ error: 'Upload cancelled' });
    });

    it('an error carries the server\'s refusal message', async () => {
        const { win, ref, outcome, serve } = await startUpload();
        const events = [];
        win.addEventListener('djust:upload:progress', (e) => events.push(e.detail));
        serve({ type: 'upload_progress', ref, progress: 0, status: 'error',
            error: 'Images must be under 2 MB.' });
        expect(await outcome).toEqual({ error: 'Images must be under 2 MB.' });
        expect(events[0].error).toBe('Images must be under 2 MB.');
    });

    it('an error without a message keeps the generic text', async () => {
        const { ref, outcome, serve } = await startUpload();
        serve({ type: 'upload_progress', ref, progress: 0, status: 'error' });
        expect(await outcome).toEqual({ error: 'Upload failed on server' });
    });

    it('ignores other push events', async () => {
        const { win, ref, serve } = await startUpload();
        serve({ type: 'render', effects: [{ kind: 'push_event', event: 'something_else',
            payload: { ref, status: 'cancelled' } }] });
        await tick();
        expect(win.djust.uploads.activeUploads.has(ref)).toBe(true);
    });
});

describe('a connection lost during an upload', () => {
    const PAGE = '<p dj-id="1">page</p><input dj-id="2" type="file" id="files" dj-upload="doc" multiple>';
    const greet = async (socket) => {
        socket.onmessage({ data: JSON.stringify({ type: 'connect', protocol: PROTOCOL, session_id: 's' }) });
        await tick();
        socket.onmessage({ data: JSON.stringify({
            type: 'mount', view: 'app.Page', version: 1, html: PAGE, has_ids: true,
        }) });
        await tick();
    };
    const drop = (socket) => {
        socket.readyState = 3;
        socket.onclose({ code: 1006, reason: '' });
    };
    function collect(win) {
        const errors = [];
        const progress = [];
        win.addEventListener('djust:upload:error', (e) => errors.push(e.detail));
        win.addEventListener('djust:upload:progress', (e) => progress.push(e.detail));
        return { errors, progress };
    }
    async function pickFiles(page, names) {
        const input = page.win.document.getElementById('files');
        Object.defineProperty(input, 'files', { configurable: true, value:
            names.map((name) => new page.win.File(['0123456789abcdef0123'], name, { type: 'text/plain' })) });
        input.dispatchEvent(new page.win.Event('change', { bubbles: true }));
        await tick(25);
    }
    const registered = (socket) => socket.sent.filter((f) => f.type === 'upload_register').map((f) => f.client_name);

    it('rejects uploadFile(), reports the error and writes nothing to the next socket', async () => {
        const { win, sockets, socket, ref, outcome } = await startUpload();
        const { errors, progress } = collect(win);
        const before = socket.binary.length;
        drop(socket);
        expect(await outcome).toEqual({ error: 'The connection was lost during the upload.' });
        expect(errors).toMatchObject([
            { file: 'a.txt', uploadName: 'doc', ref, error: 'The connection was lost during the upload.' },
        ]);
        expect(progress.map((d) => d.status)).toEqual(['error']);
        await tick(1600);
        expect(sockets.length).toBeGreaterThan(1);
        expect(socket.binary.length).toBe(before);
        expect(sockets[1].binary.length).toBe(0);
    }, 10000);

    it('the next selected file is sent once the page is connected and mounted again', async () => {
        const page = createPage();
        await tick();
        await greet(page.sockets[0]);
        page.win.djust.uploads.setConfigs({ doc: { chunk_size: 4, max_file_size: 1000 } });
        const { errors } = collect(page.win);
        await pickFiles(page, ['one.txt', 'two.txt']);
        expect(registered(page.sockets[0])).toEqual(['one.txt']);
        drop(page.sockets[0]);
        await tick(1600);
        expect(registered(page.sockets[1])).toEqual([]);
        await greet(page.sockets[1]);
        await tick(300);
        expect(registered(page.sockets[1])).toEqual(['two.txt']);
        expect(errors.map((d) => d.file)).toEqual(['one.txt']);
    }, 10000);

    it('reports every file left when the connection does not come back', async () => {
        const page = createPage();
        await tick();
        await greet(page.sockets[0]);
        page.win.djust.uploads.setConfigs({ doc: { chunk_size: 4, max_file_size: 1000 } });
        const { errors } = collect(page.win);
        await pickFiles(page, ['one.txt', 'two.txt', 'three.txt']);
        page.sockets[0].readyState = 3;
        // The server refuses the session: the client does not reconnect.
        page.sockets[0].onclose({ code: 4401, reason: '' });
        await tick(300);
        expect(errors.map((d) => d.file)).toEqual(['one.txt', 'two.txt', 'three.txt']);
        expect(errors[1].error).toBe('Not sent: there is no connection.');
    });

    it('leaving the page settles the upload as cancelled', async () => {
        const { win, outcome } = await startUpload();
        const { errors, progress } = collect(win);
        win.djust.liveViewInstance.disconnect();
        expect(await outcome).toEqual({ error: 'Upload cancelled' });
        expect(errors).toEqual([]);
        expect(progress.map((d) => d.status)).toEqual(['cancelled']);
    });
});

describe('the server\'s upload limits', () => {
    async function send(limits, bytes) {
        const page = createPage();
        await tick();
        const socket = page.sockets[0];
        socket.bufferedAmount = 0;
        socket.onmessage({ data: JSON.stringify({
            type: 'connect', protocol: PROTOCOL, session_id: 's1', ...limits,
        }) });
        await tick();
        socket.onmessage({ data: JSON.stringify({
            type: 'mount', view: 'app.Page', version: 1, html: '<p dj-id="1">page</p>', has_ids: true,
        }) });
        await tick();
        page.win.djust.uploads.setConfigs({ doc: { chunk_size: 1, max_file_size: 1000 } });
        const start = Date.now();
        page.win.djust.uploads.uploadFile(new page.win.File(['x'.repeat(bytes)], 'a.txt'), 'doc', {}).catch(() => {});
        return { socket, start };
    }

    it('are not exceeded: half a burst at once, then the rate', async () => {
        const { socket, start } = await send({ upload_rate: 100, upload_burst: 20 }, 40);
        await tick(50);
        const first = chunksSent(socket);
        expect(first).toBeGreaterThanOrEqual(10);
        // 10 at once, then 90 a second.
        expect(first).toBeLessThanOrEqual(10 + 0.09 * (Date.now() - start) + 1);
        while (!completeSent(socket) && Date.now() - start < 3000) await tick(10);
        expect(completeSent(socket)).toBe(true);
        expect(chunksSent(socket)).toBe(40);
        expect(Date.now() - start).toBeGreaterThan(300);
    });

    it('a very low rate waits a second at a time, not past the timer limit', async () => {
        const page = createPage();
        const delays = [];
        const real = page.win.setTimeout;
        page.win.setTimeout = (fn, ms, ...rest) => { delays.push(ms || 0); return real.call(page.win, fn, ms, ...rest); };
        await tick();
        const socket = page.sockets[0];
        socket.bufferedAmount = 0;
        socket.onmessage({ data: JSON.stringify({
            type: 'connect', protocol: PROTOCOL, session_id: 's1', upload_rate: 1e-9, upload_burst: 1,
        }) });
        await tick();
        socket.onmessage({ data: JSON.stringify({
            type: 'mount', view: 'app.Page', version: 1, html: '<p dj-id="1">page</p>', has_ids: true,
        }) });
        await tick();
        page.win.djust.uploads.setConfigs({ doc: { chunk_size: 1, max_file_size: 1000 } });
        page.win.djust.uploads.uploadFile(new page.win.File(['xxx'], 'a.txt'), 'doc', {}).catch(() => {});
        await tick(50);
        expect(chunksSent(socket)).toBe(1);
        expect(Math.max(...delays)).toBeLessThan(2 ** 31);
        expect(delays).toContain(1000);
    });

    it('a server that names none is sent at the default ones', async () => {
        const { socket } = await send({}, 1000);
        await tick(50);
        expect(chunksSent(socket)).toBeGreaterThanOrEqual(200);
        expect(chunksSent(socket)).toBeLessThan(1000);
    });
});
