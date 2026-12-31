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
        result: {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    connection: 'c1',
                    frames: [],
                    closed: null,
                    poll: null,
                    push: false,
                    ...reply,
                }),
            }],
        },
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
            '<!DOCTYPE html><html><head></head><body><script id="djust-mcp-app" type="application/json">{"socketTool": "show_socket", "allowUploads": true}</script></body></html>',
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

    it('starts event-driven push wait without blocking user sends', async () => {
        const { socket } = await open({ push: true, streamUri: 'ui://djust/show/stream/c1' });
        // Push wait call starts immediately with wait_ms > 0
        expect(toolCalls()).toHaveLength(2);
        expect(toolCalls()[1].params.arguments).toMatchObject({ connection: 'c1', frames: [], wait_ms: 25000 });
        // A user click sends immediately without waiting for the parked push wait call
        socket.send('{"type":"event","event":"add"}');
        expect(toolCalls()).toHaveLength(3);
        expect(toolCalls()[2].params.arguments).toEqual({
            connection: 'c1',
            frames: ['{"type":"event","event":"add"}'],
        });
    });

    it('drains immediately when host forwards notifications/resources/updated', async () => {
        await open({ push: false, streamUri: 'ui://djust/show/stream/c1' });
        expect(toolCalls()).toHaveLength(1);
        await fromHost({
            method: 'notifications/resources/updated',
            params: { uri: 'ui://djust/show/stream/c1' },
        });
        expect(toolCalls()).toHaveLength(2);
        expect(toolCalls()[1].params.arguments).toEqual({ connection: 'c1', frames: [] });
    });

    it('reorders concurrent replies strictly by server seq', async () => {
        const { socket, events } = await open({ push: true, seq: 1, frames: ['first'] });
        const waitCall = toolCalls()[1];
        socket.send('click');
        const clickCall = toolCalls()[2];
        // Reply seq 3 arrives before seq 2 while waitCall is still in flight
        await answer(clickCall, { push: true, seq: 3, frames: ['third'] });
        expect(events).toEqual([['open', undefined], ['message', 'first']]);
        await answer(waitCall, { push: true, seq: 2, frames: ['second'] });
        expect(events).toEqual([
            ['open', undefined],
            ['message', 'first'],
            ['message', 'second'],
            ['message', 'third'],
        ]);
    });

    it('encodes binary upload frames as ordered b64: payloads', async () => {
        const { socket } = await open({});
        const payload = new Uint8Array([1, 2, 3, 4, 255]);
        socket.send(payload);
        expect(toolCalls()).toHaveLength(2);
        expect(toolCalls()[1].params.arguments.frames).toEqual([
            'b64:' + Buffer.from(payload).toString('base64'),
        ]);
    });

    it('publishes modelContext and djust:mcp_context via ui/update-model-context', async () => {
        await open({ modelContext: { selected: 42 } });
        const update = posted.find((m) => m.method === 'ui/update-model-context');
        expect(update).toBeDefined();
        expect(update.params.structuredContent).toEqual({ selected: 42 });
    });

    it('forwards djust:mcp_message via ui/message', async () => {
        const { events } = await open({
            frames: [JSON.stringify({ type: 'push_event', event: 'djust:mcp_message', payload: { role: 'user', text: 'Hi' } })],
        });
        expect(events).toEqual([['open', undefined]]);
        const msg = posted.find((m) => m.method === 'ui/message');
        expect(msg.params).toEqual({ role: 'user', content: [{ type: 'text', text: 'Hi' }] });
    });

    it('extracts djust:mcp_context and djust:mcp_message from render.effects while preserving patches', async () => {
        const { events } = await open({
            frames: [
                JSON.stringify({
                    type: 'render',
                    patches: [{ type: 'SetText', path: [0], text: 'ok' }],
                    effects: [
                        { kind: 'push_event', event: 'djust:mcp_context', payload: { structuredContent: { count: 9 } } },
                        { kind: 'push_event', event: 'djust:mcp_message', payload: { role: 'user', text: 'Done' } },
                        { kind: 'push_event', event: 'app:toast', payload: { msg: 'kept' } },
                    ],
                }),
            ],
        });
        const rendered = JSON.parse(events[1][1]);
        expect(rendered.patches).toHaveLength(1);
        expect(rendered.effects).toEqual([{ kind: 'push_event', event: 'app:toast', payload: { msg: 'kept' } }]);
        expect(posted.find((m) => m.method === 'ui/update-model-context').params.structuredContent).toEqual({ count: 9 });
        expect(posted.find((m) => m.method === 'ui/message').params.content[0].text).toBe('Done');
    });

    it('shows native <dialog> consent prompt with textContent safety and sends decision', async () => {
        await open({
            frames: [
                JSON.stringify({
                    type: 'push_event',
                    event: 'djust:mcp_consent_request',
                    payload: {
                        request_id: 'req_1',
                        action: 'delete_all',
                        scope: 'click',
                        destructive: true,
                        reason: '<img src=x onerror=alert(1)>',
                        params: { id: 7 },
                    },
                }),
            ],
        });
        const dialog = window.document.querySelector('dialog.djust-mcp-consent');
        expect(dialog).not.toBeNull();
        // XSS safety: untrusted reason must be rendered as text, never HTML
        expect(dialog.querySelector('img')).toBeNull();
        expect(dialog.textContent).toContain('<img src=x onerror=alert(1)>');
        // Destructive prompt omits "Allow for 5 min" and places Deny first so showModal() focuses it safely
        const firstBtn = dialog.querySelector('button');
        expect(firstBtn.value).toBe('deny');
        expect(dialog.querySelector('button[value="allow_session"]')).toBeNull();

        dialog.querySelector('button[value="allow_once"]').click();
        await tick();
        const decisionCall = toolCalls().at(-1);
        expect(JSON.parse(decisionCall.params.arguments.frames[0])).toEqual({
            type: 'mcp_consent_decision',
            request_id: 'req_1',
            decision: 'allow_once',
        });
    });

    it('shows active consent bar and sends revoke decision on click', async () => {
        await open({
            frames: [
                JSON.stringify({
                    type: 'push_event',
                    event: 'djust:mcp_consent_status',
                    payload: { active: true, scope: 'click', envelope_id: 'env_1' },
                }),
            ],
        });
        const bar = window.document.querySelector('.djust-mcp-consent-bar');
        expect(bar).not.toBeNull();
        expect(bar.textContent).toContain('scope: click');
        bar.querySelector('button').click();
        await tick();
        const revokeCall = toolCalls().at(-1);
        expect(JSON.parse(revokeCall.params.arguments.frames[0])).toEqual({
            type: 'mcp_consent_decision',
            decision: 'revoke',
        });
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
