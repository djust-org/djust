/**
 * Tests for the Live Turn-Timing Flamebar in the browser Debug Panel (#4521).
 *
 * Exercises the real built debug-panel.js IIFE via debug-panel-harness.js:
 * - Streaming per-turn phase timing across WebSocket, SSE, and HTTP fallback
 * - Stacked phase flamebar rendering (handler, render, diff, send + nested DB)
 * - Slow-turn highlights (N+1 query spike, large state serialization,
 *   full-HTML fallback reason, slow turn)
 * - Turn deduplication across WS hook + handleServerResponse
 * - Transport/flagged filtering, search, keyboard-accessible row toggle,
 *   Events tab inline flamebar, export/import, and XSS escaping
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { createPanel } from './helpers/debug-panel-harness.js';

const IMG = '<img src=x onerror=window.__pwned=1>';
const ATTR = '" onmouseover="window.__pwned=1';

function tabContent(panel) {
    return panel.panel.querySelector('.djust-tab-content');
}

function makeTurnTiming(overrides = {}) {
    return {
        turn_id: 1,
        event: 'filter_items',
        transport: 'ws',
        handler: 12.5,
        db_queries: 3,
        db_ms: 8.2,
        render: 6.4,
        diff: 1.8,
        send: 0.7,
        total: 22.0,
        patch_bytes: 512,
        html_bytes: 0,
        patch_count: 4,
        retained_kb: 48.5,
        state_bytes: 2048,
        fallback_reason: null,
        n_plus_one: 0,
        highlights: [],
        ...overrides,
    };
}

describe('Debug Panel — Turn-Timing Flamebar (#4521)', () => {
    let panel;

    beforeEach(() => {
        delete window.__pwned;
        panel = createPanel();
        panel.open();
    });

    afterEach(() => {
        panel.destroy();
        delete window.__pwned;
        vi.restoreAllMocks();
    });

    it('registers the Timings tab with valid SVG icon and renders empty state', () => {
        expect(panel.tabs.has('timings')).toBe(true);
        panel.switchTab('timings');
        expect(tabContent(panel).textContent).toContain('No turn timings captured yet');
        const tabBtn = panel.panel.querySelector('.djust-tab[data-tab="timings"]');
        expect(tabBtn).toBeTruthy();
        const svg = tabBtn.querySelector('svg');
        expect(svg.getAttribute('viewBox')).toBe('0 0 16 16');
    });

    it('streams per-turn phase timings across WebSocket, SSE, and HTTP fallback', () => {
        panel.processDebugInfo({ turn_timing: makeTurnTiming({ turn_id: 1, event: 'ws_evt', transport: 'ws' }) });
        panel.processDebugInfo({ turn_timing: makeTurnTiming({ turn_id: 2, event: 'sse_evt', transport: 'sse' }) });
        panel.processDebugInfo({ turn_timing: makeTurnTiming({ turn_id: 3, event: 'http_evt', transport: 'http' }) });

        expect(panel.turnHistory).toHaveLength(3);
        panel.switchTab('timings');
        const root = tabContent(panel);

        expect(root.querySelectorAll('.turn-row')).toHaveLength(3);
        expect(root.querySelector('.turn-row[data-transport="ws"]')).toBeTruthy();
        expect(root.querySelector('.turn-row[data-transport="sse"]')).toBeTruthy();
        expect(root.querySelector('.turn-row[data-transport="http"]')).toBeTruthy();
        expect(root.textContent).toContain('ws_evt');
        expect(root.textContent).toContain('sse_evt');
        expect(root.textContent).toContain('http_evt');
    });

    it('deduplicates identical turn_id across WebSocket hook and handleServerResponse', () => {
        const payload = { turn_timing: makeTurnTiming({ turn_id: 42, event: 'save', db_queries: 20 }) };
        panel.processDebugInfo(payload);
        panel.processDebugInfo(payload);

        expect(panel.turnHistory).toHaveLength(1);
        expect(panel.warningCount).toBe(1);
    });

    it('renders stacked phase segments (handler, render, diff, send) plus nested DB track', () => {
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 10,
                event: 'load_report',
                handler: 20.0,
                db_queries: 4,
                db_ms: 15.0,
                render: 10.0,
                diff: 3.0,
                send: 2.0,
                total: 35.0,
                patch_bytes: 1536,
                retained_kb: 120.4,
            }),
        });
        panel.switchTab('timings');
        const root = tabContent(panel);

        expect(root.querySelector('.flamebar-seg-handler[data-ms="20.00"]')).toBeTruthy();
        expect(root.querySelector('.flamebar-seg-render[data-ms="10.00"]')).toBeTruthy();
        expect(root.querySelector('.flamebar-seg-diff[data-ms="3.00"]')).toBeTruthy();
        expect(root.querySelector('.flamebar-seg-send[data-ms="2.00"]')).toBeTruthy();
        expect(root.querySelector('.turn-flamebar-db-fill[data-ms="15.00"]')).toBeTruthy();

        const flamebar = root.querySelector('.turn-flamebar[role="img"]');
        expect(flamebar).toBeTruthy();
        expect(flamebar.getAttribute('aria-label')).toContain('load_report');
        expect(flamebar.getAttribute('aria-label')).toContain('DB 4 queries');

        expect(root.textContent).toContain('4q · 15.0ms');
        expect(root.textContent).toContain('1.5KB patch');
        expect(root.textContent).toContain('120.4 KB');
    });

    it('highlights N+1 query spikes, large state serialization, and full-HTML fallbacks', () => {
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 21,
                event: 'n_plus_one_evt',
                db_queries: 18,
                db_ms: 42.0,
                n_plus_one: 12,
                highlights: [], // exercise client-side analyzer too
            }),
        });
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 22,
                event: 'big_state_evt',
                state_bytes: 65536,
                retained_kb: 420.0,
                highlights: [],
            }),
        });
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 23,
                event: 'fallback_evt',
                patch_bytes: 0,
                html_bytes: 18432,
                fallback_reason: 'no_patches',
                highlights: [],
            }),
        });
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 24,
                event: 'first_mount_evt',
                patch_bytes: 0,
                html_bytes: 4096,
                fallback_reason: 'first_render',
                highlights: [],
            }),
        });

        panel.switchTab('timings');
        const root = tabContent(panel);

        expect(root.querySelector('[data-highlight-kind="n_plus_one"]')).toBeTruthy();
        expect(root.querySelector('[data-highlight-kind="large_state"]')).toBeTruthy();
        expect(root.querySelector('[data-highlight-kind="full_html_fallback"]')).toBeTruthy();

        expect(root.textContent).toContain('N+1 query spike');
        expect(root.textContent).toContain('Large state serialization');
        expect(root.textContent).toContain('Full-HTML fallback');
        expect(root.textContent).toContain('no_patches');
        expect(root.textContent).toContain('18.0KB HTML');

        // first_render is benign and must NOT be flagged as a regression
        const firstRenderEntry = panel.turnHistory.find(t => t.event === 'first_mount_evt');
        expect(firstRenderEntry.highlights).toHaveLength(0);
    });

    it('expands a turn row with accessible aria-expanded and semantic breakdown table', () => {
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 30,
                event: 'checkout',
                total: 180.0,
                handler: 120.0,
                db_queries: 8,
                db_ms: 95.0,
                n_plus_one: 6,
                fallback_reason: 'patch_compression',
            }),
        });
        panel.switchTab('timings');
        const root = tabContent(panel);

        const headerBtn = root.querySelector('button.turn-row-header');
        const details = root.querySelector('.turn-row-details');
        expect(headerBtn.getAttribute('aria-expanded')).toBe('false');
        expect(details.style.display).toBe('none');

        panel.toggleTurnRow(headerBtn);
        expect(headerBtn.getAttribute('aria-expanded')).toBe('true');
        expect(details.style.display).toBe('block');

        const table = details.querySelector('table.turn-breakdown-table');
        expect(table).toBeTruthy();
        expect(table.querySelectorAll('thead th[scope="col"]').length).toBe(3);
        expect(table.querySelectorAll('tbody th[scope="row"]').length).toBeGreaterThanOrEqual(8);
        expect(details.textContent).toContain('select_related()');
        expect(details.textContent).toContain('patch_compression');

        panel.toggleTurnRow(headerBtn);
        expect(headerBtn.getAttribute('aria-expanded')).toBe('false');
        expect(details.style.display).toBe('none');
    });

    it('filters turns by transport, flagged-only toggle, and search query', () => {
        panel.processDebugInfo({ turn_timing: makeTurnTiming({ turn_id: 40, event: 'fast_ws', transport: 'ws' }) });
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 41,
                event: 'slow_sse',
                transport: 'sse',
                total: 250.0,
                handler: 200.0,
            }),
        });
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 42,
                event: 'fallback_http',
                transport: 'http',
                fallback_reason: 'digest_miss',
            }),
        });
        panel.switchTab('timings');

        panel.onTimingTransportFilter('sse');
        expect(tabContent(panel).querySelectorAll('.turn-row')).toHaveLength(1);
        expect(tabContent(panel).textContent).toContain('slow_sse');

        panel.clearTimingFilters();
        expect(tabContent(panel).querySelectorAll('.turn-row')).toHaveLength(3);

        panel.toggleTimingFlaggedOnly();
        expect(tabContent(panel).querySelectorAll('.turn-row')).toHaveLength(2);
        expect(tabContent(panel).textContent).not.toContain('fast_ws');

        panel.state.searchQuery = 'digest_miss';
        panel.performSearch();
        expect(tabContent(panel).querySelectorAll('.turn-row')).toHaveLength(1);
        expect(tabContent(panel).textContent).toContain('fallback_http');
    });

    it('attaches compact inline flamebar to matching recent event in Events tab', () => {
        panel.captureEvent({
            type: 'event',
            handler: 'update_cart',
            params: { qty: 2 },
            duration: 45.0,
        });
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 50,
                event: 'update_cart',
                n_plus_one: 4,
                db_queries: 5,
                db_ms: 21.0,
            }),
        });

        panel.switchTab('events');
        const root = tabContent(panel);
        expect(root.querySelector('.event-inline-flamebar')).toBeTruthy();
        expect(root.textContent).toContain('N+1 query spike');
        expect(root.textContent).toContain('Turn Timing Breakdown');
    });

    it('clears and imports/exports turnHistory safely', async () => {
        panel.processDebugInfo({ turn_timing: makeTurnTiming({ turn_id: 60, event: 'alpha' }) });
        expect(panel.turnHistory).toHaveLength(1);

        panel.clear();
        expect(panel.turnHistory).toHaveLength(0);
        expect(panel._seenTurnIds.size).toBe(0);

        const session = {
            events: [],
            network: [],
            patches: [],
            timings: [
                makeTurnTiming({ turn_id: 61, event: 'imported_evt', transport: 'http', fallback_reason: 'size' }),
            ],
        };
        vi.spyOn(window.HTMLInputElement.prototype, 'click').mockImplementation(function () {
            this.onchange({ target: { files: [new window.File([JSON.stringify(session)], 's.json')] } });
        });
        panel.import();
        await vi.waitFor(() => expect(panel.turnHistory).toHaveLength(1));
        expect(panel.turnHistory[0].event).toBe('imported_evt');
        expect(panel.turnHistory[0].highlights.some(h => h.kind === 'full_html_fallback')).toBe(true);
    });

    it('escapes untrusted strings in turn timings and highlights (XSS prevention)', () => {
        panel.processDebugInfo({
            turn_timing: makeTurnTiming({
                turn_id: 70,
                event: IMG,
                transport: ATTR + IMG,
                fallback_reason: IMG,
                highlights: [
                    { kind: ATTR, severity: 'error', label: IMG, detail: ATTR + IMG },
                ],
            }),
        });
        panel.switchTab('timings');
        const root = tabContent(panel);

        root.querySelectorAll('img').forEach(i => i.dispatchEvent(new window.Event('error')));
        expect(root.querySelectorAll('img')).toHaveLength(0);
        expect(root.querySelectorAll('[onerror],[onmouseover],[onclick*="__pwned"]')).toHaveLength(0);
        expect(window.__pwned).toBeUndefined();
        expect(root.textContent).toContain(IMG);
    });
});
