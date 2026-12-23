/**
 * Integration tests for the debug panel using the real IIFE code (Issue #184)
 *
 * Unlike the replicated-logic tests in debug_event_filter.test.js etc.,
 * these tests evaluate the actual debug-panel.js IIFE and exercise
 * the real DjustDebugPanel class methods.
 */

import { readFileSync } from 'node:fs';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { createPanel, loadPanel, PANEL_SOURCE_PATH } from './helpers/debug-panel-harness.js';

describe('Debug Panel Harness — IIFE loading', () => {
    afterEach(() => {
        delete window.DjustDebugPanel;
        delete window.djustDebugPanel;
    });

    it('loads DjustDebugPanel class onto window', () => {
        const PanelClass = loadPanel();
        expect(PanelClass).toBeDefined();
        expect(typeof PanelClass).toBe('function');
        expect(window.DjustDebugPanel).toBe(PanelClass);
    });

    it('does not export class when DEBUG_MODE is false', () => {
        window.DEBUG_MODE = false;
        delete window.DjustDebugPanel;
        const source = readFileSync(PANEL_SOURCE_PATH, 'utf-8');
        const fn = new Function(source);
        fn.call(window);
        expect(window.DjustDebugPanel).toBeUndefined();
    });

    it('creates a panel instance with DOM elements', () => {
        const panel = createPanel();
        expect(panel).toBeDefined();
        expect(panel.state).toBeDefined();
        expect(panel.eventHistory).toEqual([]);
        expect(panel.button).toBeTruthy();
        expect(panel.panel).toBeTruthy();
    });
});

describe('Debug Panel Harness — Event Filtering (real code)', () => {
    let panel;

    beforeEach(() => {
        panel = createPanel();
        // Add sample events — last entry uses `name` instead of `handler`
        // to test the fallback path (event.handler || event.name)
        panel.eventHistory = [
            { handler: 'increment', timestamp: Date.now(), params: { amount: 1 } },
            { handler: 'decrement', timestamp: Date.now() },
            { handler: 'search', timestamp: Date.now(), error: 'Not found' },
            { handler: 'fetch_data', timestamp: Date.now(), params: { id: 5 } },
            { name: 'click_handler', timestamp: Date.now(), error: 'Timeout' },
        ];
    });

    afterEach(() => {
        panel.destroy();
    });

    it('renders all events when no filters active', () => {
        panel.state.filters.eventName = '';
        panel.state.filters.eventStatus = 'all';
        const html = panel.renderEventsTab();
        // All 5 events should appear
        expect(html).toContain('increment');
        expect(html).toContain('decrement');
        expect(html).toContain('search');
        expect(html).toContain('fetch_data');
        expect(html).toContain('click_handler');
    });

    it('filters by name via onEventNameFilter', () => {
        panel.onEventNameFilter('inc');
        // State should be updated
        expect(panel.state.filters.eventName).toBe('inc');
        const html = panel.renderEventsTab();
        expect(html).toContain('increment');
        expect(html).not.toContain('fetch_data');
    });

    it('filters by status via onEventStatusFilter', () => {
        panel.onEventStatusFilter('errors');
        expect(panel.state.filters.eventStatus).toBe('errors');
        const html = panel.renderEventsTab();
        expect(html).toContain('search');
        expect(html).toContain('click_handler');
        // Success events should not appear in the event items
        // (they may appear in filter controls, so check the events-list section)
        expect(html).toContain('2 / 5');
    });

    it('combines name and status filters', () => {
        panel.onEventNameFilter('search');
        panel.onEventStatusFilter('errors');
        const html = panel.renderEventsTab();
        expect(html).toContain('1 / 5');
    });

    it('clears filters via clearEventFilters', () => {
        panel.onEventNameFilter('test');
        panel.onEventStatusFilter('errors');
        panel.clearEventFilters();
        expect(panel.state.filters.eventName).toBe('');
        expect(panel.state.filters.eventStatus).toBe('all');
    });

    it('shows empty state when no events match', () => {
        panel.onEventNameFilter('nonexistent');
        const html = panel.renderEventsTab();
        expect(html).toContain('No events match the current filters');
    });
});

describe('Debug Panel Harness — Event Replay (real code)', () => {
    let panel;
    let mockSendEvent;

    beforeEach(() => {
        mockSendEvent = vi.fn().mockReturnValue(true);
        window.djust = window.djust || {};
        window.djust.liveViewInstance = { sendEvent: mockSendEvent };
        panel = createPanel();
        panel.eventHistory = [
            { handler: 'increment', timestamp: Date.now(), params: { amount: 1 } },
            { handler: 'decrement', timestamp: Date.now() },
            { name: 'search', timestamp: Date.now(), params: { query: 'test' } },
            { timestamp: Date.now() }, // no handler or name
        ];
    });

    afterEach(() => {
        panel.destroy();
        delete window.djust.liveViewInstance;
    });

    it('replays event with handler and params via real replayEvent', () => {
        const btn = document.createElement('button');
        btn.textContent = '⟳';
        btn.className = 'event-replay-btn';
        panel.replayEvent(0, btn);
        expect(mockSendEvent).toHaveBeenCalledWith('increment', { amount: 1 });
    });

    it('replays event without params', () => {
        const btn = document.createElement('button');
        btn.textContent = '⟳';
        btn.className = 'event-replay-btn';
        panel.replayEvent(1, btn);
        expect(mockSendEvent).toHaveBeenCalledWith('decrement', {});
    });

    it('uses name field as fallback', () => {
        const btn = document.createElement('button');
        btn.textContent = '⟳';
        btn.className = 'event-replay-btn';
        panel.replayEvent(2, btn);
        expect(mockSendEvent).toHaveBeenCalledWith('search', { query: 'test' });
    });

    it('does nothing for event without handler or name', () => {
        const btn = document.createElement('button');
        btn.textContent = '⟳';
        btn.className = 'event-replay-btn';
        panel.replayEvent(3, btn);
        expect(mockSendEvent).not.toHaveBeenCalled();
    });

    it('shows error when no liveView connection', () => {
        delete window.djust.liveViewInstance;
        const btn = document.createElement('button');
        btn.textContent = '⟳';
        btn.className = 'event-replay-btn';
        panel.replayEvent(0, btn);
        expect(mockSendEvent).not.toHaveBeenCalled();
        // Button should show error state
        expect(btn.classList.contains('replay-error')).toBe(true);
    });

    it('shows error when sendEvent fails', () => {
        mockSendEvent.mockReturnValue(false);
        const btn = document.createElement('button');
        btn.textContent = '⟳';
        btn.className = 'event-replay-btn';
        panel.replayEvent(0, btn);
        expect(btn.classList.contains('replay-error')).toBe(true);
    });
});

describe('Debug Panel Harness — State Persistence (real code)', () => {
    let panel;

    beforeEach(() => {
        localStorage.clear();
    });

    afterEach(() => {
        if (panel) panel.destroy();
        localStorage.clear();
    });

    it('generates scoped state key from view class', () => {
        window.DJUST_DEBUG_INFO = { view_class: 'CounterView' };
        panel = createPanel();
        expect(panel._stateKey()).toBe('djust-debug-state:CounterView');
    });

    it('falls back to global key when no view class', () => {
        delete window.DJUST_DEBUG_INFO;
        panel = createPanel();
        expect(panel._stateKey()).toBe('djust-debug-state:global');
    });

    it('saves only UI preferences via saveState', () => {
        delete window.DJUST_DEBUG_INFO;
        panel = createPanel();
        panel.state.isOpen = true;
        panel.state.activeTab = 'network';
        panel.state.filters.eventName = 'should-not-persist';
        panel.saveState();

        const saved = JSON.parse(localStorage.getItem('djust-debug-state:global'));
        expect(saved.isOpen).toBe(true);
        expect(saved.activeTab).toBe('network');
        expect(saved.filters).toBeUndefined();
        expect(saved.eventName).toBeUndefined();
    });

    it('loads saved state on construction', () => {
        delete window.DJUST_DEBUG_INFO;
        localStorage.setItem(
            'djust-debug-state:global',
            JSON.stringify({ isOpen: false, activeTab: 'patches' })
        );
        panel = createPanel();
        expect(panel.state.activeTab).toBe('patches');
    });

    it('handles corrupt saved state gracefully', () => {
        delete window.DJUST_DEBUG_INFO;
        localStorage.setItem('djust-debug-state:global', 'not-json');
        // Should not throw
        panel = createPanel();
        expect(panel.state.activeTab).toBe('events'); // default
    });
});

describe('Debug Panel Harness — Network Message Inspection (real code)', () => {
    let panel;
    let originalClipboard;

    beforeEach(() => {
        originalClipboard = navigator.clipboard;
        panel = createPanel();
        panel.networkHistory = [
            { direction: 'sent', payload: { type: 'event', event: 'increment', params: { amount: 1 } }, size: 64, timestamp: Date.now() },
            { direction: 'received', payload: { type: 'response', patches: [{ op: 'replace' }], _debug: {} }, size: 128, timestamp: Date.now() },
            { direction: 'sent', payload: {}, size: 2, timestamp: Date.now() },
            { direction: 'received', data: 'binary-data', size: 32, timestamp: Date.now() },
        ];
    });

    afterEach(() => {
        panel.destroy();
        // Restore original clipboard to prevent leaking between tests
        Object.defineProperty(navigator, 'clipboard', {
            value: originalClipboard,
            writable: true,
            configurable: true,
        });
    });

    it('renders network tab with messages', () => {
        const html = panel.renderNetworkTab();
        expect(html).toContain('event');
        expect(html).toContain('response');
        expect(html).not.toContain('No WebSocket messages captured yet');
    });

    it('renders empty state when no messages', () => {
        panel.networkHistory = [];
        const html = panel.renderNetworkTab();
        expect(html).toContain('No WebSocket messages captured yet');
    });

    it('copyNetworkPayload calls clipboard API', async () => {
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.defineProperty(navigator, 'clipboard', {
            value: { writeText },
            writable: true,
            configurable: true,
        });

        const btn = document.createElement('button');
        btn.textContent = 'Copy JSON';
        await panel.copyNetworkPayload(btn, 0);
        // Flush microtasks for the clipboard promise chain
        await new Promise(r => setTimeout(r, 0));

        expect(writeText).toHaveBeenCalled();
        const arg = writeText.mock.calls[0][0];
        const parsed = JSON.parse(arg);
        expect(parsed.event).toBe('increment');
    });
});

describe('Debug Panel Harness — Bootstrap from DJUST_DEBUG_INFO (#189)', () => {
    let panel;

    afterEach(() => {
        if (panel) panel.destroy();
        delete window.DJUST_DEBUG_INFO;
    });

    it('processDebugInfo populates handlers from initial debug data', () => {
        panel = createPanel();
        panel.processDebugInfo({
            handlers: {
                increment: { name: 'increment', description: 'Add one', params: [], decorators: {} },
                decrement: { name: 'decrement', description: 'Sub one', params: [], decorators: {} },
            },
        });
        expect(panel.handlers).toBeDefined();
        expect(Object.keys(panel.handlers)).toContain('increment');
        expect(Object.keys(panel.handlers)).toContain('decrement');
    });

    it('processDebugInfo populates variables from initial debug data', () => {
        panel = createPanel();
        panel.processDebugInfo({
            variables: {
                count: { name: 'count', type: 'int', value: '0' },
                message: { name: 'message', type: 'str', value: "'hello'" },
            },
        });
        expect(panel.variables).toBeDefined();
        expect(panel.variables.count.value).toBe('0');
        expect(panel.variables.message.type).toBe('str');
    });

    it('processDebugInfo populates components from initial debug data', () => {
        panel = createPanel();
        panel.processDebugInfo({
            components: { root: { name: 'AppRoot', children: [] } },
        });
        expect(panel.components).toBeDefined();
        expect(panel.components.root.name).toBe('AppRoot');
    });

    it('processDebugInfo is a no-op when called with null', () => {
        panel = createPanel();
        panel.processDebugInfo(null);
        // handlers/variables should remain at their defaults (empty or undefined)
        expect(panel.handlers).toBeFalsy();
    });

    it('captures initial state snapshot when variables are provided', () => {
        panel = createPanel();
        panel.processDebugInfo({
            variables: {
                count: { name: 'count', type: 'int', value: '42' },
            },
        });
        // stateHistory should have one entry from the mount
        expect(panel.stateHistory.length).toBe(1);
        expect(panel.stateHistory[0].trigger).toBe('mount');
    });
});

describe('Debug Panel Harness — Handlers tab with dict format (#195)', () => {
    let panel;

    afterEach(() => {
        if (panel) panel.destroy();
    });

    it('renderHandlersTab handles object/dict handlers without crashing', () => {
        panel = createPanel();
        panel.handlers = {
            increment: { name: 'increment', description: 'Add one', params: [], decorators: {} },
            decrement: { name: 'decrement', description: 'Sub one', params: [], decorators: {} },
        };
        const html = panel.renderHandlersTab();
        expect(html).toContain('increment');
        expect(html).toContain('decrement');
        expect(html).not.toContain('No event handlers detected');
    });

    it('renderHandlersTab handles array handlers', () => {
        panel = createPanel();
        panel.handlers = [
            { name: 'increment', description: 'Add one', params: [], decorators: {} },
        ];
        const html = panel.renderHandlersTab();
        expect(html).toContain('increment');
    });

    it('renderHandlersTab shows empty state for null handlers', () => {
        panel = createPanel();
        panel.handlers = null;
        const html = panel.renderHandlersTab();
        expect(html).toContain('No event handlers detected');
    });
});

describe('Debug Panel Harness — processDebugInfo patches (#196)', () => {
    let panel;

    afterEach(() => {
        if (panel) panel.destroy();
    });

    it('processDebugInfo populates patchHistory from patches array', () => {
        panel = createPanel();
        panel.processDebugInfo({
            patches: [
                { type: 'SetText', path: [0, 1], text: 'hello' },
                { type: 'SetAttr', path: [0, 2], key: 'class', value: 'active' },
            ],
            performance: { render_time: 1.5, diff_time: 0.3 },
        });
        expect(panel.patchHistory.length).toBe(1); // one patch entry (containing 2 ops)
        expect(panel.patchHistory[0].patches).toHaveLength(2);
    });

    it('processDebugInfo ignores empty patches array', () => {
        panel = createPanel();
        panel.processDebugInfo({ patches: [] });
        expect(panel.patchHistory.length).toBe(0);
    });
});

describe('Debug Panel Harness — _hookExistingWebSocket (#196)', () => {
    let panel;

    afterEach(() => {
        if (panel) panel.destroy();
        delete window.djust;
    });

    it('hooks into existing WebSocket instance', () => {
        const mockSend = vi.fn();
        const mockWs = {
            send: mockSend,
            onmessage: null,
            readyState: 1,
        };
        window.djust = { liveViewInstance: { ws: mockWs } };

        panel = createPanel();
        // hookIntoLiveView is called during init, which calls _hookExistingWebSocket

        expect(mockWs._djustDebugHooked).toBe(true);
        // Original send should still be callable through the wrapper
        mockWs.send(JSON.stringify({ type: 'ping' }));
        expect(mockSend).toHaveBeenCalled();
    });

    it('does not double-hook the same WebSocket', () => {
        const mockWs = {
            send: vi.fn(),
            onmessage: null,
            readyState: 1,
        };
        window.djust = { liveViewInstance: { ws: mockWs } };

        panel = createPanel();
        const hookedSend = mockWs.send;

        // Call again — should not re-wrap
        panel._hookExistingWebSocket();
        expect(mockWs.send).toBe(hookedSend);
    });

    it('no-ops when no LiveView instance exists', () => {
        window.djust = {};
        panel = createPanel();
        // Should not throw
        expect(panel).toBeDefined();
    });

    it('reassigns pre-existing onmessage through the setter when handler already exists (#367)', () => {
        // Regression test: before the fix, _hookExistingWebSocket called
        // desc.get/set.call(ws) which throws "TypeError: Illegal invocation"
        // in Chrome/Edge because V8 brand checks reject .call() on native
        // WebSocket IDL getter/setter functions from external code.
        //
        // The fix reads/writes ws.onmessage via property access so the
        // patched WebSocket.prototype setter handles the wrapping.
        const originalHandler = vi.fn();
        let stored = originalHandler;
        const setterCalls = [];
        const mockWs = { send: vi.fn(), readyState: 1 };
        Object.defineProperty(mockWs, 'onmessage', {
            get: () => stored,
            set: (fn) => { setterCalls.push(fn); stored = fn; },
            configurable: true,
        });

        window.djust = { liveViewInstance: { ws: mockWs } };
        // Should not throw (was "TypeError: Illegal invocation" before fix)
        expect(() => { panel = createPanel(); }).not.toThrow();

        // _hookExistingWebSocket must have re-assigned onmessage through the
        // setter — in production that triggers the patched prototype setter
        // which wraps the handler with _handleReceivedMessage.
        expect(setterCalls.length).toBeGreaterThan(0);
        expect(setterCalls[setterCalls.length - 1]).toBe(originalHandler);
        expect(mockWs._djustDebugHooked).toBe(true);
    });
});

describe('Debug Panel — Search functionality (#454)', () => {
    let panel;

    beforeEach(() => {
        panel = createPanel();
        panel.eventHistory = [
            { handler: 'increment', timestamp: Date.now(), params: { amount: 1 } },
            { handler: 'decrement', timestamp: Date.now() },
            { handler: 'fetch_data', timestamp: Date.now(), error: 'Timeout', params: { id: 5 } },
        ];
        panel.networkHistory = [
            { direction: 'sent', type: 'event', size: 64, timestamp: Date.now(), payload: { type: 'event', handler: 'increment' } },
            { direction: 'received', type: 'patch', size: 128, timestamp: Date.now(), payload: { type: 'patch', html: '<div>2</div>' } },
        ];
        panel.patchHistory = [
            { count: 2, timestamp: Date.now(), patches: [{ type: 'SetAttr', path: '/div/0', value: 'active' }] },
            { count: 1, timestamp: Date.now(), patches: [{ type: 'Replace', path: '/span/1', value: 'hello' }] },
        ];
    });

    afterEach(() => {
        panel.destroy();
    });

    it('performSearch() triggers a re-render without throwing', () => {
        panel.state.searchQuery = 'increment';
        expect(() => panel.performSearch()).not.toThrow();
    });

    it('filters events by search query (handler name)', () => {
        panel.state.searchQuery = 'increment';
        panel.state.filters.eventName = '';
        panel.state.filters.eventStatus = 'all';
        const html = panel.renderEventsTab();
        expect(html).toContain('increment');
        expect(html).not.toContain('decrement');
        expect(html).not.toContain('fetch_data');
    });

    it('filters events by search query (error message)', () => {
        panel.state.searchQuery = 'timeout';
        panel.state.filters.eventName = '';
        panel.state.filters.eventStatus = 'all';
        const html = panel.renderEventsTab();
        expect(html).toContain('fetch_data');
        expect(html).not.toContain('increment');
    });

    it('filters events by search query (params JSON)', () => {
        panel.state.searchQuery = '"amount"';
        panel.state.filters.eventName = '';
        panel.state.filters.eventStatus = 'all';
        const html = panel.renderEventsTab();
        expect(html).toContain('increment');
        expect(html).not.toContain('fetch_data');
    });

    it('shows all events when searchQuery is empty', () => {
        panel.state.searchQuery = '';
        panel.state.filters.eventName = '';
        panel.state.filters.eventStatus = 'all';
        const html = panel.renderEventsTab();
        expect(html).toContain('increment');
        expect(html).toContain('decrement');
        expect(html).toContain('fetch_data');
    });

    it('filters network messages by search query (type)', () => {
        panel.state.searchQuery = 'patch';
        const html = panel.renderNetworkTab();
        expect(html).toContain('patch');
        expect(html).not.toContain('increment');
    });

    it('filters patches by search query (patch type)', () => {
        panel.state.searchQuery = 'setat';
        const html = panel.renderPatchesTab();
        expect(html).toContain('SetAttr');
        expect(html).not.toContain('Replace');
    });

    it('shows all patches when searchQuery is empty', () => {
        panel.state.searchQuery = '';
        const html = panel.renderPatchesTab();
        expect(html).toContain('SetAttr');
        expect(html).toContain('Replace');
    });
});

describe('Debug Panel — SVG icons not double-escaped (#613)', () => {
    let panel;

    beforeEach(() => {
        panel = createPanel();
    });

    afterEach(() => {
        panel.destroy();
    });

    it('tab icon SVGs have correct viewBox attribute in DOM', () => {
        // The tab buttons are created by renderTabButtons() which sets innerHTML
        // with the icon SVGs. Verify the SVG elements have correct attributes.
        const svgs = panel.panel.querySelectorAll('.djust-tab-icon svg');
        expect(svgs.length).toBeGreaterThan(0);
        for (const svg of svgs) {
            const viewBox = svg.getAttribute('viewBox');
            expect(viewBox).toBe('0 0 16 16');
            // viewBox must NOT start with a quote character (double-escape symptom)
            expect(viewBox).not.toMatch(/^"/);
            expect(viewBox).not.toContain('&amp;');
            expect(viewBox).not.toContain('&quot;');
        }
    });

    it('tab icon SVGs have correct path d attribute in DOM', () => {
        const paths = panel.panel.querySelectorAll('.djust-tab-icon svg path');
        expect(paths.length).toBeGreaterThan(0);
        for (const path of paths) {
            const d = path.getAttribute('d');
            expect(d).toBeTruthy();
            // d must start with a valid SVG path command, not a quote
            expect(d).toMatch(/^[MmZzLlHhVvCcSsQqTtAa]/);
            expect(d).not.toContain('&amp;');
            expect(d).not.toContain('&quot;');
        }
    });

    it('panel header SVGs have correct viewBox attribute', () => {
        // The panel header buttons (export, import, clear, settings, close)
        // also contain SVGs set via innerHTML
        const headerSvgs = panel.panel.querySelectorAll('.djust-panel-controls svg');
        expect(headerSvgs.length).toBeGreaterThan(0);
        for (const svg of headerSvgs) {
            const viewBox = svg.getAttribute('viewBox');
            expect(viewBox).toBe('0 0 16 16');
        }
    });
});

describe('Debug Panel Harness — debug_auto_open_on_error', () => {
    afterEach(() => {
        delete window.DJUST_DEBUG_INFO;
    });

    it('opens on the first warning only when the server says so', () => {
        const panel = createPanel();
        delete window.DJUST_DEBUG_INFO;
        expect(panel._shouldAutoOpen()).toBe(false);
        window.DJUST_DEBUG_INFO = { config: { autoOpenOnError: false } };
        expect(panel._shouldAutoOpen()).toBe(false);
        window.DJUST_DEBUG_INFO = { config: { autoOpenOnError: true } };
        expect(panel._shouldAutoOpen()).toBe(true);
    });
});
