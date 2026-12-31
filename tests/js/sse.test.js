/**
 * Unit tests for 03b-sse.ts (SSE fallback transport)
 *
 * These tests cover the parts of LiveViewSSE that don't depend on the full
 * client runtime (global functions like handleServerResponse, bindLiveViewEvents,
 * etc.). Integration behaviour (mount, event dispatch, DOM updates) is covered
 * by Python test_sse.py for the server side.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';

// ------------------------------------------------------------------ //
// Minimal global stubs required by the module
// ------------------------------------------------------------------ //

global.window = global.window || {};
global.window.djust = global.window.djust || {};

// Stubs for functions LiveViewSSE calls inside handleMessage
global.clientVdomVersion = 0;
global.setClientVdomVersion = (value) => { global.clientVdomVersion = value; };
global.installMountEventConfig = vi.fn();
// Owner contracts are exercised with the full bundle in parameter_contract_mounts.test.js.
global._installParameterContracts = vi.fn();
global._recordParameterContractFrame = vi.fn((transport, data) => {
    // The isolated transport test only needs a receipt token. Actual ordering
    // and replay use the unmodified helper in parameter_contract_renders.test.js.
    transport._parameterContractFrames ??= new WeakMap();
    transport._parameterContractFrames.set(data, 0);
});
global.cancelPendingRateLimits = vi.fn();
global._stampDjIds = vi.fn();
global.bindLiveViewEvents = vi.fn();
global.handleServerResponse = vi.fn();
// Sibling from 02-response-handler.ts; modules 00-20 share one scope in the
// built bundle, so provide it here the same way as handleServerResponse.
global.stripClientOwnedFrameFlags = vi.fn();
global.storeSignedSnapshot = vi.fn();
// Siblings from 13b-view-slots.ts (#3252): events name the view they belong to.
global.slotIdFor = vi.fn(() => null);
global.slotFrameFields = (targetId) => (targetId ? { target_id: targetId } : {});
global.globalLoadingManager = { stopLoading: vi.fn() };
global._releaseControls = vi.fn();
global.dispatchPushEventToHooks = vi.fn();

// Minimal EventSource stub
class EventSourceStub {
    constructor(url) {
        this.url = url;
        this.readyState = EventSource.CONNECTING;
        EventSourceStub.lastInstance = this;
    }
    close() {
        this.readyState = EventSource.CLOSED;
    }
}
EventSourceStub.CONNECTING = 0;
EventSourceStub.OPEN = 1;
EventSourceStub.CLOSED = 2;
global.EventSource = EventSourceStub;

// ------------------------------------------------------------------ //
// Load the module under test
// ------------------------------------------------------------------ //

// We can't directly import a plain-JS class file that uses globals, so we
// eval it with the globals in scope. This mirrors how the browser loads it.
import { readFileSync } from 'fs';
import { fileURLToPath } from 'url';
import { dirname, resolve } from 'path';
import { readClientSource } from '../../scripts/client-source.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const src = readClientSource(
    resolve(__dirname, '../../python/djust/static/djust/src/03b-sse.ts')
);
// The frame handling SSE shares with the WebSocket transport.
const frameDispatchSource = readClientSource(
    resolve(__dirname, '../../python/djust/static/djust/src/02c-frame-dispatch.ts')
);
const requestSource = readClientSource(
    resolve(__dirname, '../../python/djust/static/djust/src/04-cache.ts')
);
// The page's tab id (#4106): connect() and the mount frame send it, so the
// real helper is loaded rather than a stub.
const constantsSource = readClientSource(
    resolve(__dirname, '../../python/djust/static/djust/src/00b-core-constants.ts')
);
const tabIdStart = constantsSource.indexOf('function djustTabId()');
const tabIdSource = constantsSource.slice(tabIdStart, constantsSource.indexOf('\n}\n', tabIdStart) + 3);
// #4125: the reconnect and slot remounts read the query through djustQueryParams().
const queryParamsStart = constantsSource.indexOf('function djustQueryParams(');
const queryParamsSource = constantsSource.slice(
    queryParamsStart, constantsSource.indexOf('\n}\n', queryParamsStart) + 3,
);
// The page-mount hold both transports share (#4434), from 03-websocket.ts.
const wsSource = readClientSource(
    resolve(__dirname, '../../python/djust/static/djust/src/03-websocket.ts')
);
const pageMountHoldSource = wsSource.slice(
    wsSource.indexOf('const PAGE_MOUNT_HOLD_MS'),
    wsSource.indexOf('\n};\n', wsSource.indexOf('const _pageMountHold')) + 4,
);
// Use the real shared registry rather than mocking acknowledgement semantics.
eval(tabIdSource + '\n' + queryParamsSource + '\n' + requestSource.slice(requestSource.indexOf('// Event sequencing'),
    requestSource.indexOf('// State management')) + '\n' + frameDispatchSource + '\n'
    + pageMountHoldSource + '\n' + src); // eslint-disable-line no-eval

const { LiveViewSSE } = global.window.djust;

// ------------------------------------------------------------------ //
// Tests
// ------------------------------------------------------------------ //

describe('LiveViewSSE', () => {
    let sse;

    beforeEach(() => {
        sse = new LiveViewSSE();
        vi.clearAllMocks();
    });

    describe('constructor', () => {
        it('starts with enabled=true, viewMounted=false', async () => {
            expect(sse.enabled).toBe(true);
            expect(sse.viewMounted).toBe(false);
        });

        it('initialises stats counters at zero', async () => {
            expect(sse.stats.sent).toBe(0);
            expect(sse.stats.received).toBe(0);
        });
    });

    describe('_generateSessionId', () => {
        it('returns a UUID-shaped string', async () => {
            const id = sse._generateSessionId();
            expect(id).toMatch(
                /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
            );
        });

        it('returns a unique ID on each call', async () => {
            const ids = new Set(Array.from({ length: 10 }, () => sse._generateSessionId()));
            expect(ids.size).toBe(10);
        });
    });

    describe('sendEvent', () => {
        it('returns false when disabled', async () => {
            sse.enabled = false;
            expect(sse.sendEvent('increment', {})).toBe(false);
        });

        it('returns false when viewMounted=false', async () => {
            sse.enabled = true;
            sse.viewMounted = false;
            expect(sse.sendEvent('increment', {})).toBe(false);
        });

        it('returns server completion and posts when enabled and mounted', async () => {
            sse.enabled = true;
            sse.viewMounted = true;
            sse.sseBaseUrl = '/djust/sse/test-id/';

            global.fetch = vi.fn().mockResolvedValue({
                ok: true,
                json: () => Promise.resolve({ ok: true }),
            });

            const result = sse.sendEvent('increment', { count: 1 });

            expect(typeof result.then).toBe('function');
            const ref = JSON.parse(global.fetch.mock.calls[0][1].body).ref;
            expect(Number.isSafeInteger(ref)).toBe(true);
            // #1237: sendEvent now delegates through sendMessage to /message/.
            expect(global.fetch).toHaveBeenCalledWith(
                '/djust/sse/test-id/message/',
                expect.objectContaining({
                    method: 'POST',
                    body: JSON.stringify({
                        type: 'event',
                        event: 'increment',
                        params: { count: 1 },
                        ref,
                    }),
                })
            );
            expect(sse.lastEventName).toBe('increment');
            expect(sse.stats.sent).toBe(1);
        });
    });

    describe('startHeartbeat', () => {
        it('is a no-op (SSE uses server-side keepalives)', async () => {
            expect(() => sse.startHeartbeat()).not.toThrow();
        });
    });

    describe('disconnect', () => {
        it('closes the EventSource and resets state', async () => {
            sse.connect('myapp.views.TestView', {});
            sse.viewMounted = true;

            sse.disconnect();

            expect(sse.eventSource).toBeNull();
            expect(sse.viewMounted).toBe(false);
            expect(sse.sessionId).toBeNull();
        });

        it('is safe to call when not connected', async () => {
            expect(() => sse.disconnect()).not.toThrow();
        });
    });

    describe('handleMessage', () => {
        it('sets viewMounted on mount message', async () => {
            await sse.handleMessage({
                type: 'mount',
                view: 'myapp.views.Test',
                version: 5,
            });
            expect(sse.viewMounted).toBe(true);
            expect(global.clientVdomVersion).toBe(5);
        });

        it('strips client-owned frame flags before dispatching (#2829)', async () => {
            const sse = new LiveViewSSE();
            global.stripClientOwnedFrameFlags.mockClear();
            await sse.handleMessage({ type: 'render', patches: [], version: 2 });
            expect(global.stripClientOwnedFrameFlags).toHaveBeenCalledWith(
                expect.objectContaining({ type: 'render' }),
            );
        });

        // An event in flight: its ref, as the server echoes it (#4309).
        function sendTracked(eventName) {
            sse.enabled = true;
            sse.viewMounted = true;
            sse.sseBaseUrl = '/djust/sse/test-id/';
            global.fetch = vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve({ ok: true }) });
            sse.sendEvent(eventName, {});
            return JSON.parse(global.fetch.mock.calls[0][1].body).ref;
        }

        it('calls handleServerResponse on a render frame with patches', async () => {
            const ref = sendTracked('increment');
            await sse.handleMessage({
                type: 'render',
                patches: [],
                version: 2,
                ref,
            });
            expect(global.handleServerResponse).toHaveBeenCalledWith(
                expect.objectContaining({ type: 'render' }),
                'increment',
                null,
                sse
            );
            expect(sse.lastEventName).toBeNull();
        });

        it('a reply without a ref is applied but settles no request (#4309)', async () => {
            const ref = sendTracked('search');
            await sse.handleMessage({ type: 'render' });
            await sse.handleMessage({ type: 'render', patches: [], version: 2 });
            expect(global.globalLoadingManager.stopLoading).not.toHaveBeenCalled();
            expect(global.handleServerResponse).toHaveBeenCalledWith(
                expect.objectContaining({ type: 'render' }), undefined, undefined, sse
            );
            expect(sse.lastEventName).toBe('search');
            await sse.handleMessage({ type: 'render', ref });
            // The acknowledgement settles the request; handleServerResponse
            // (stubbed here) ends its loading state.
            expect(global.handleServerResponse).toHaveBeenLastCalledWith(
                expect.objectContaining({ ref }), 'search', null, sse
            );
            expect(sse.lastEventName).toBeNull();
        });

        it('calls handleServerResponse on a render frame with html', async () => {
            await sse.handleMessage({
                type: 'render',
                html: '<div>hello</div>',
                version: 3,
            });
            expect(global.handleServerResponse).toHaveBeenCalled();
        });

        it('a render acknowledgement (no DOM part) settles its event through handleServerResponse', async () => {
            const ref = sendTracked('search');
            await sse.handleMessage({ type: 'render', ref });
            expect(global.handleServerResponse).toHaveBeenCalledWith(
                expect.objectContaining({ ref }), 'search', null, sse
            );
            expect(sse.lastEventName).toBeNull();
        });

        it('keeps loading state on noop with async_pending=true', async () => {
            sse.lastEventName = 'generate';
            await sse.handleMessage({ type: 'render', async_pending: true });
            // stopLoading should NOT be called
            expect(global.globalLoadingManager.stopLoading).not.toHaveBeenCalled();
        });

        it('dispatches djust:error event on error message', async () => {
            const listener = vi.fn();
            global.window.addEventListener('djust:error', listener);

            await sse.handleMessage({ type: 'error', error: 'Something broke' });

            expect(listener).toHaveBeenCalled();
            global.window.removeEventListener('djust:error', listener);
        });

        it('reloads page on reload message', async () => {
            const reloadMock = vi.fn();
            Object.defineProperty(global.window, 'location', {
                value: { reload: reloadMock, href: '' },
                writable: true,
                configurable: true,
            });

            await sse.handleMessage({ type: 'reload' });

            expect(reloadMock).toHaveBeenCalled();
        });
    });
});
