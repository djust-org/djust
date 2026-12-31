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
    // Frames are numbered in the order they are answered with, unless `first` says otherwise.
    let numbered;
    const answer = (call, reply) => {
        const first = reply.first ?? numbered;
        numbered = Math.max(numbered, first + (reply.frames || []).length);
        const full = { connection: 'c1', epoch: 0, first, frames: [], closed: null, poll: null, wait: false, ended: '', ...reply };
        return fromHost({ id: call.id, result: { content: [{ type: 'text', text: JSON.stringify(full) }] } });
    };
    const texts = (events) => events.filter(([kind]) => kind === 'message').map(([, data]) => data);
    const last = () => toolCalls().at(-1).params.arguments;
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
            '<!DOCTYPE html><script id="djust-mcp-app" type="application/json">{"socketTool": "show_socket", "staticUrl": "/static/", "origin": "https://shop.example", "actions": true}</script>',
            { url: 'http://localhost/', runScripts: 'outside-only' }
        );
        window = dom.window;
        posted = [];
        numbered = 0;
        host = { postMessage: (message) => posted.push(message) };
        window.__host = host;
        window.scrollTo = () => {};
        window.eval(source);
        await fromHost({ id: 1, result: { hostCapabilities: { updateModelContext: {} }, hostContext: { theme: 'dark', styles: { variables: { '--x': 'red', color: 'blue' } } } } });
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
        expect(toolCalls()[2].params.arguments).toEqual({ connection: 'c1', seen: [0, 3], frames: ['2', '3'] });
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

    describe('live updates', () => {
        it('keeps one call open, and sends a click in a second one', async () => {
            const { socket, events } = await open({ frames: ['a'], wait: true });
            expect(last()).toEqual({ connection: 'c1', seen: [0, 1], wait: 2000 });
            socket.send('click');
            const [, waiting, click] = toolCalls();
            expect(click.params.arguments).toEqual({ connection: 'c1', seen: [0, 1], frames: ['click'] });
            await answer(waiting, { wait: true, ended: 'call' });
            expect(toolCalls()).toHaveLength(3); // not while the click is out
            await answer(click, { frames: ['b'], wait: true });
            expect(texts(events)).toEqual(['a', 'b']);
            expect(last()).toEqual({ connection: 'c1', seen: [0, 2], wait: 25000 });
        });

        it('delivers replies that cross in the order the server made them', async () => {
            const { socket, events } = await open({ wait: true });
            socket.send('click');
            const [, waiting, click] = toolCalls();
            await answer(click, { first: 1, frames: ['second'], wait: true });
            expect(texts(events)).toEqual([]);
            await answer(waiting, { first: 0, frames: ['first'], wait: true, ended: 'frames' });
            expect(texts(events)).toEqual(['first', 'second']);
        });

        it('goes on waiting when an older reply, that says not to, comes last', async () => {
            const { socket } = await open({ wait: true });
            socket.send('work');
            const [, waiting, work] = toolCalls();
            await answer(work, { frames: ['started'], wait: true });
            await answer(waiting, { first: 0, wait: false, ended: 'call' });
            expect(last().wait).toBe(25000);
        });

        it('polls when the host makes a click wait for the open call', async () => {
            let now = 1000;
            window.Date.now = () => now;
            const { socket } = await open({ wait: true, poll: 5 });
            now += 1000;
            socket.send('click');
            const [, waiting, click] = toolCalls();
            now += 2000;
            await answer(waiting, { wait: true, poll: 5, ended: 'timeout' });
            await answer(click, { wait: true, poll: 5 });
            await new Promise((resolve) => setTimeout(resolve, 30));
            expect(toolCalls()).toHaveLength(4);
            expect(last()).toEqual({ connection: 'c1', seen: [0, 0], frames: [] });
        });

        it('asks again for what a lost open call held, without a new view', async () => {
            const { events } = await open({ frames: ['a'], wait: true, poll: 5 });
            await fromHost({ id: toolCalls()[1].id, error: { code: -32001, message: 'timed out' } });
            expect(last()).toEqual({ connection: 'c1', seen: [0, 1], frames: [], resend: true });
            await answer(toolCalls()[2], { first: 1, frames: ['b', 'c'], wait: true, poll: 5 });
            expect(texts(events)).toEqual(['a', 'b', 'c']);
            await new Promise((resolve) => setTimeout(resolve, 30));
            expect(last().wait).toBeUndefined();
        });

        it('starts counting anew when the view moved, and ignores the process it left', async () => {
            const { socket, events } = await open({ frames: ['a', 'b'], wait: true });
            socket.send('click');
            const [, waiting, click] = toolCalls();
            await answer(click, { epoch: 1, first: 0, frames: ['recovery'], wait: true });
            await answer(waiting, { epoch: 0, first: 2, frames: ['stale'], closed: 1000, ended: 'frames' });
            expect(texts(events)).toEqual(['a', 'b', 'recovery']);
            expect(socket.readyState).toBe(window.WebSocket.OPEN);
            expect(last()).toMatchObject({ seen: [1, 1], wait: 2000 });
        });
    });

    describe('images', () => {
        const PNG = 'data:image/png;base64,AAAA';
        const later = () => new Promise((resolve) => setTimeout(resolve, 5));
        const assets = (call, found) => fromHost({
            id: call.id, result: { content: [{ type: 'text', text: JSON.stringify({ assets: found }) }] },
        }).then(later);
        const frames = (events) => texts(events).map((text) => JSON.parse(text));

        it('fetches the static files a frame shows, once, before the client gets it', async () => {
            const html = '<!--dj-if--><img src="/static/a.png"><p style="color:red;background:url(\'/static/b.png\')">x</p>'
                + '<img srcset="/static/a.png 1x, /static/b.png 2x">';
            const { socket, events } = await open({ frames: [JSON.stringify({ type: 'mount', html }), '"after"'] });
            expect(texts(events)).toEqual([]);
            expect(last()).toEqual({ connection: 'c1', assets: ['/static/a.png', '/static/b.png'] });
            await assets(toolCalls().at(-1), { '/static/a.png': PNG, '/static/b.png': PNG });
            const [mount, after] = frames(events);
            const page = new window.DOMParser().parseFromString(mount.html, 'text/html');
            expect(page.images[0].getAttribute('src')).toBe(PNG);
            expect(page.images[1].getAttribute('srcset')).toBe(`${PNG} 1x, ${PNG} 2x`);
            expect(page.querySelector('p').getAttribute('style')).toBe(`color:red;background:url("${PNG}")`);
            expect(page.querySelector('p').textContent).toBe('x');
            expect(mount.html).toContain('<!--dj-if-->');
            expect(after).toBe('after');

            socket.send('click');
            const patches = [
                { type: 'SetAttr', path: [0], key: 'src', value: '/static/b.png' },
                { type: 'SetAttr', path: [0], key: 'title', value: '/static/b.png' },
                { type: 'InsertChild', node: { tag: 'div', attrs: {}, children: [{ tag: 'img', attrs: { src: '/static/a.png' }, children: [] }] } },
            ];
            const count = toolCalls().length;
            await answer(toolCalls().at(-1), { frames: [JSON.stringify({ type: 'patch', patches })] });
            const sent = frames(events).at(-1).patches;
            expect(sent.map((p) => p.value)).toEqual([PNG, '/static/b.png', undefined]);
            expect(sent[2].node.children[0].attrs.src).toBe(PNG);
            expect(toolCalls()).toHaveLength(count);
        });

        it('names the site for what it cannot fetch, and leaves other URLs alone', async () => {
            const html = '<img src="/media/p.jpg"><img src="https://cdn.example/x.png"><img src="/static/gone.png"><img src="//h/x">';
            const { events } = await open({ frames: [JSON.stringify({ html })] });
            await assets(toolCalls().at(-1), { '/static/gone.png': null });
            expect(frames(events)[0].html.match(/src="[^"]*"/g)).toEqual([
                'src="https://shop.example/media/p.jpg"', 'src="https://cdn.example/x.png"',
                'src="https://shop.example/static/gone.png"', 'src="//h/x"',
            ]);
        });

        it('asks again for what did not fit, and shows the page when that fails', async () => {
            const html = '<img src="/static/a.png"><img src="/static/b.png">';
            const { events } = await open({ frames: [JSON.stringify({ html })] });
            await assets(toolCalls().at(-1), { '/static/a.png': PNG });
            expect(last().assets).toEqual(['/static/b.png']);
            vi.spyOn(window.console, 'error').mockImplementation(() => {});
            await fromHost({ id: toolCalls().at(-1).id, error: { message: 'no' } });
            await later();
            expect(frames(events)[0].html).toContain(PNG);
        });
    });

    describe('requests of the model', () => {
        const ID = 'abcdefghijklmnopqrstuv';
        const told = (message) => JSON.stringify({ type: 'mcp_app', ...message });
        const ask = (more) => told({ do: 'ask', id: 'r1', title: 'Ship', params: [['order', '7'], ['note', '<img src=x onerror=alert(1)>']], ...more });
        const dialog = () => window.document.querySelector('dialog');
        const button = (text) => [...dialog().querySelectorAll('button')].find((b) => b.textContent === text);
        const later = () => { const now = window.Date.now(); window.Date.now = () => now + 1000; };
        const sent = () => last().frames.map((frame) => JSON.parse(frame));

        it('names the view, whichever comes first', async () => {
            await open({});
            const result = { content: [{ type: 'text', text: `View id: ${ID}\n\nView id: ${'x'.repeat(22)}\n` }] };
            await fromHost({ method: 'ui/notifications/tool-result', params: result });
            expect(sent()).toEqual([{ type: 'view_id', id: ID }]);
            await answer(toolCalls().at(-1), { closed: 1006 });
            new window.WebSocket('ws://x/').onopen = () => {};
            await tick();
            await answer(toolCalls().at(-1), {});
            expect(sent()).toEqual([{ type: 'view_id', id: ID }]);
        });

        it('ignores a result that names none', async () => {
            await open({});
            const text = `Hello\nView id: ${ID}\n`;
            await fromHost({ method: 'ui/notifications/tool-result', params: { content: [{ type: 'text', text }] } });
            expect(toolCalls()).toHaveLength(1);
        });

        it('shows all that is asked, as text, and sends the answer', async () => {
            await open({ frames: [ask()] });
            expect(dialog().textContent).toContain('<img src=x onerror=alert(1)>');
            expect(dialog().querySelector('img')).toBe(null);
            // A click meant for the page.
            button('Approve').click();
            button('Decline').click();
            expect(toolCalls()).toHaveLength(1);
            later();
            button('Approve').click();
            expect(sent()).toEqual([{ type: 'action_answer', id: 'r1', approved: true }]);
            expect(dialog()).toBe(null);
        });

        it('takes Escape for a no', async () => {
            await open({ frames: [ask()] });
            later();
            dialog().dispatchEvent(new window.Event('cancel', { cancelable: true }));
            expect(sent()).toEqual([{ type: 'action_answer', id: 'r1', approved: false }]);
        });

        it('closes the request with its connection', async () => {
            await open({ frames: [ask()], closed: 1006 });
            expect(dialog()).toBe(null);
        });

        const settle = async (message) => {
            window.document.body.innerHTML = '<div dj-root>shipped 7</div>';
            await open({ frames: [ask(), told({ do: 'settled', id: 'r1', text: 'Outcome.', ...message })] });
            expect(dialog()).toBe(null);
            await new Promise((resolve) => setTimeout(resolve, 80));
            return posted.filter((m) => m.method === 'ui/update-model-context').map((m) => m.params.content[0].text);
        };

        it('tells what the page shows after it ran', async () => {
            expect(await settle({ ran: true, late: false })).toEqual([]);
            expect(sent()).toEqual([{ type: 'action_shown', id: 'r1', text: 'shipped 7' }]);
        });

        it('tells the model by the host when no call waits', async () => {
            expect(await settle({ ran: true, late: true })).toEqual(['Outcome.\n\nThe page now shows:\nshipped 7']);
        });

        it('shares nothing of the page after a no', async () => {
            expect(await settle({ ran: false, late: true })).toEqual(['Outcome.']);
            expect(toolCalls()).toHaveLength(1);
        });
    });

    describe('uploads', () => {
        const chunk = (size, fill = 7) => new window.Uint8Array(size).fill(fill).buffer;

        it('carries binary frames as Base64, in order with the others', async () => {
            const { socket } = await open({});
            socket.send('before');
            await answer(toolCalls()[1], {});
            socket.send('{"type":"upload_register"}');
            socket.send(chunk(20000));
            socket.send('after');
            await answer(toolCalls()[2], {});
            const [frame, after] = last().frames;
            expect(after).toBe('after');
            const { type, data } = JSON.parse(frame);
            expect(type).toBe('upload_frame');
            expect(Buffer.from(data, 'base64').equals(Buffer.alloc(20000, 7))).toBe(true);
        });

        it('limits what one call carries, and says how much waits', async () => {
            const { socket } = await open({});
            const size = 200 * 1024;
            for (let i = 0; i < 4; i++) socket.send(chunk(size, i));
            expect(last().frames).toHaveLength(1);
            expect(socket.bufferedAmount).toBe(4 * size);
            await answer(toolCalls().at(-1), {});
            expect(last().frames).toHaveLength(2);
            expect(socket.bufferedAmount).toBe(3 * size);
            await answer(toolCalls().at(-1), {});
            expect(last().frames).toHaveLength(1);
            await answer(toolCalls().at(-1), {});
            expect(socket.bufferedAmount).toBe(0);

            socket.send(chunk(900 * 1024)); // larger than a call should be: alone
            expect(last().frames).toHaveLength(1);
        });
    });

    describe('navigation', () => {
        const page = (html) => { window.document.body.innerHTML = html; };
        const sent = () => last().frames.map((frame) => JSON.parse(frame));
        const click = (selector, init) => window.document.querySelector(selector)
            .dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true, ...init }));

        it.each([
            ['<a href="/orders/3/">x</a>', {}, { how: 'link', to: '/orders/3/' }],
            ['<a href="?page=2">x</a>', { ctrlKey: true }, { how: 'open', to: '?page=2' }],
            ['<a href="/x" target="_blank">x</a>', {}, { how: 'open', to: '/x' }],
            ['<a href="?tab=b" dj-patch>x</a>', {}, { how: 'patch', to: '?tab=b' }],
            ['<button dj-patch="?tab=b">x</button>', {}, { how: 'patch', to: '?tab=b' }],
            ['<a dj-navigate="/orders/">x</a>', {}, { how: 'redirect', to: '/orders/' }],
        ])('sends %s %j to the server', async (html, init, frame) => {
            await open({});
            page(html);
            const own = vi.fn();
            window.document.body.firstChild.addEventListener('click', own);
            click('a, button', init);
            expect(sent()).toEqual([{ type: 'navigate', ...frame }]);
            // The client's own handlers would need a URL.
            expect(own).toHaveBeenCalledTimes(html.includes('dj-') ? 0 : 1);
        });

        it('fills in the value of a field with dj-patch', async () => {
            await open({});
            page('<select dj-patch="?sort={value}"><option value="a&b" selected></option></select>');
            window.document.querySelector('select').dispatchEvent(new window.Event('change', { bubbles: true }));
            expect(sent()).toEqual([{ type: 'navigate', how: 'patch', to: '?sort=a%26b' }]);
        });

        it('leaves anchors, other schemes and handled clicks alone', async () => {
            await open({});
            const count = posted.length;
            for (const html of ['<a href="#x">x</a>', '<a href="mailto:a@b.c">x</a>', '<a href="/x" onclick="return false">x</a>']) {
                page(html);
                window.document.querySelector('a').addEventListener('click', (e) => e.preventDefault());
                click('a');
            }
            expect(posted).toHaveLength(count);
        });

        it('does what the server says, and tells the client nothing', async () => {
            const { events } = await open({ frames: ['{"type": "mcp_app", "do": "open", "url": "https://shop.example/x"}'] });
            expect(texts(events)).toEqual([]);
            expect(posted.at(-1)).toMatchObject({ method: 'ui/open-link', params: { url: 'https://shop.example/x' } });

            window.scrollTo = vi.fn();
            const liveRedirectMount = vi.fn();
            const navigation = {};
            window.djust = { liveViewInstance: { liveRedirectMount }, navigation };
            window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
            const target = { view: 'shop.Orders', url: '/orders/', params: { page: '2' } };
            navigation.handleNavigation({ action: 'live_patch', path: '/x' });
            navigation.handleNavigation({ action: 'live_redirect', path: '/orders/', params: { page: 2 } });
            expect(sent()).toEqual([{ type: 'navigate', how: 'redirect', to: '/orders/', params: { page: 2 } }]);
            await answer(toolCalls().at(-1), { frames: [JSON.stringify({ type: 'mcp_app', do: 'mount', ...target })] });
            expect(liveRedirectMount).toHaveBeenCalledWith({ type: 'live_redirect_mount', ...target });
        });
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
