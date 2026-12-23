/**
 * mcp-app-bridge.js: the WebSocket stand-in of a LiveView shown as an MCP App.
 * The real sandbox and client are covered by tests/playwright/test_mcp_app.py.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const source = fs.readFileSync('./python/djust/static/djust/mcp-app-bridge.js', 'utf-8')
    // jsdom's top window is its own parent; the test plays the host instead.
    .replace('window.parent', 'window.__host');

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('mcp-app-bridge', () => {
    let window, posted, host;

    const fromHost = (message, sender = host) => {
        const event = new window.Event('message');
        event.data = { jsonrpc: '2.0', ...message };
        event.source = sender;
        window.dispatchEvent(event);
        return tick();
    };
    const toolCalls = () => posted.filter((m) => m.method === 'tools/call');
    const answer = (call, reply) => fromHost({
        id: call.id,
        result: { content: [{ type: 'text', text: JSON.stringify({ connection: 'c1', frames: [], closed: null, poll: null, ...reply }) }] },
    });
    const open = async (reply) => {
        const socket = new window.WebSocket('ws://x/ws/live/');
        const events = [];
        for (const kind of ['open', 'message', 'close', 'error']) {
            socket['on' + kind] = (event) => events.push([kind, event.data ?? event.code]);
        }
        await fromHost({ method: 'ui/notifications/tool-input', params: { arguments: { who: 'Ada' } } });
        await answer(toolCalls().at(-1), reply);
        return { socket, events };
    };

    beforeEach(async () => {
        const dom = new JSDOM(
            '<!DOCTYPE html><script id="djust-mcp-app" type="application/json">{"socketTool": "show_socket"}</script>',
            { url: 'http://localhost/', runScripts: 'outside-only' }
        );
        window = dom.window;
        posted = [];
        host = { postMessage: (message) => posted.push(message) };
        window.__host = host;
        window.eval(source);
        await fromHost({ id: 1, result: { hostContext: { theme: 'dark', styles: { variables: { '--x': 'red', color: 'blue' } } } } });
    });

    it('completes the handshake and applies the host theme', () => {
        expect(posted[0]).toMatchObject({ method: 'ui/initialize', params: { protocolVersion: '2026-01-26' } });
        expect(posted[1].method).toBe('ui/notifications/initialized');
        const root = window.document.documentElement;
        expect(root.getAttribute('data-theme')).toBe('dark');
        expect(root.style.getPropertyValue('--x')).toBe('red');
        expect(root.style.color).toBe('');
    });

    it('opens with the tool arguments, once they arrive', async () => {
        new window.WebSocket('ws://x/');
        await tick();
        expect(toolCalls()).toHaveLength(0);
        await fromHost({ method: 'ui/notifications/tool-input', params: { arguments: { who: 'Ada' } } });
        expect(toolCalls()[0].params).toEqual({ name: 'show_socket', arguments: { arguments: { who: 'Ada' } } });
    });

    it('delivers frames in order and holds sends while a call is out', async () => {
        const { socket, events } = await open({ frames: ['a', 'b'] });
        expect(events).toEqual([['open', undefined], ['message', 'a'], ['message', 'b']]);
        socket.send('1');
        socket.send('2');
        socket.send('3');
        expect(toolCalls()).toHaveLength(2);
        await answer(toolCalls()[1], { frames: ['c'] });
        expect(toolCalls()[2].params.arguments).toEqual({ connection: 'c1', frames: ['2', '3'] });
    });

    it('polls only when asked to', async () => {
        await open({ poll: 5 });
        await new Promise((resolve) => setTimeout(resolve, 30));
        expect(toolCalls()).toHaveLength(2);
        await answer(toolCalls()[1], { poll: null });
        await new Promise((resolve) => setTimeout(resolve, 30));
        expect(toolCalls()).toHaveLength(2);
    });

    it('closes as a lost connection when a call fails', async () => {
        const { socket, events } = await open({});
        socket.send('1');
        await fromHost({ id: toolCalls()[1].id, error: { code: -32000, message: 'gone' } });
        expect(events.at(-1)).toEqual(['close', 1006]);
        expect(socket.readyState).toBe(window.WebSocket.CLOSED);
    });

    it('passes on the server\'s close code', async () => {
        const { events } = await open({ closed: 4403 });
        expect(events.at(-1)).toEqual(['close', 4403]);
    });

    it('closes the view before it answers teardown', async () => {
        await open({});
        await fromHost({ id: 'bye', method: 'ui/resource-teardown', params: {} });
        expect(toolCalls()[1].params.arguments).toEqual({ connection: 'c1', close: true });
        expect(posted.some((m) => m.id === 'bye')).toBe(false);
        await answer(toolCalls()[1], { closed: 1000 });
        await tick();
        expect(posted.at(-1)).toEqual({ jsonrpc: '2.0', id: 'bye', result: {} });
    });

    it('ignores messages that are not from the host', async () => {
        new window.WebSocket('ws://x/');
        await fromHost({ method: 'ui/notifications/tool-input', params: { arguments: {} } }, { postMessage() {} });
        expect(toolCalls()).toHaveLength(0);
    });

    it('raises submit itself, for a sandbox without allow-forms', () => {
        const { document } = window;
        document.body.innerHTML = '<form><input name="n" required><button>Go</button></form>';
        const submitted = vi.fn((event) => event.preventDefault());
        document.addEventListener('submit', submitted);
        document.querySelector('button').click();
        expect(submitted).not.toHaveBeenCalled(); // the required field is empty
        document.querySelector('input').value = 'x';
        document.querySelector('button').click();
        expect(submitted).toHaveBeenCalledTimes(1);
    });

    it('opens web links through the host', () => {
        window.document.body.innerHTML = '<a href="https://djust.org/">x</a>';
        window.document.querySelector('a').click();
        expect(posted.at(-1)).toMatchObject({ method: 'ui/open-link', params: { url: 'https://djust.org/' } });
    });
});
