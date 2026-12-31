/**
 * Tests for the IndexedDB offline mutation queue, optimistic rollback pairing,
 * reconnect FIFO replay, and Service Worker Background Sync (#4531).
 */

import { describe, it, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';
import path from 'path';
import vm from 'vm';

const STATIC = path.resolve('python/djust/static/djust');
const CLIENT_JS = fs.readFileSync(path.join(STATIC, 'client.js'), 'utf-8');
const SW_JS = fs.readFileSync(path.join(STATIC, 'service-worker.js'), 'utf-8');

function createDom(bodyHtml) {
    const dom = new JSDOM(
        `<!DOCTYPE html><html><head></head><body>${bodyHtml}</body></html>`,
        { url: 'http://localhost/board/', runScripts: 'dangerously' }
    );
    const { window } = dom;
    window.DJUST_USE_WEBSOCKET = false;
    window.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} };
    window.eval(CLIENT_JS);
    return { dom, window };
}

describe('Offline mutation queue & optimistic rollback (#4531)', () => {
    it('queues eligible offline events, holds optimistic local writes, and replays FIFO on reconnect', async () => {
        const { window } = createDom(`
            <div dj-root dj-offline-queue="toggle_like,add_note" data-dj-local='{"liked": false}'>
                <button id="like-btn"
                        data-dj-local-bind='{"aria-pressed": "liked"}'
                        aria-pressed="false"
                        dj-click="toggle_like">Like</button>
                <span id="pending-count" data-dj-offline-queue-count>0</span>
            </div>
        `);

        const { djust } = window;
        const btn = window.document.getElementById('like-btn');
        const badge = window.document.getElementById('pending-count');

        djust._localBindings.sync(window.document);
        djust.offlineQueue.configure({ events: ['toggle_like', 'add_note'], version: 1 });
        djust.offlineQueue.setForceOffline(true);

        const queuedEvents = [];
        window.addEventListener('djust:offline-queued', (e) => queuedEvents.push(e.detail));

        // Perform an optimistic local write paired with an offline-safe event.
        const guess = djust._localBindings.write(btn, { key: 'liked', optimistic: true }, true);
        expect(btn.getAttribute('aria-pressed')).toBe('true');

        const params1 = { item_id: 42, _targetElement: btn };
        djust._localBindings.claim(params1, [guess]);
        await djust.handleEvent('toggle_like', params1);

        // Second queued mutation (FIFO order + inline positional _args + version chaining check)
        await djust.handleEvent('add_note', { _args: ['offline note'], _targetElement: btn });

        // Optimistic write stays held while offline (NOT rolled back!)
        expect(btn.getAttribute('aria-pressed')).toBe('true');
        expect(btn.classList.contains('dj-offline-pending')).toBe(true);
        expect(window.document.body.dataset.djOfflinePending).toBe('2');
        expect(badge.textContent).toBe('2');
        expect(queuedEvents.length).toBe(2);

        const pending = await djust.offlineQueue.getPending();
        expect(pending.map((p) => p.event)).toEqual(['toggle_like', 'add_note']);
        expect(pending[0].base_version).toBe(1);
        expect(pending[1].base_version).toBe(1);
        expect(pending[1].params).toEqual({ _args: ['offline note'] });

        // Reconnect: mock liveViewInstance.sendEvent to answer each offline_replay in order.
        const sentReplays = [];
        const syncedEvents = [];
        window.addEventListener('djust:offline-synced', (e) => syncedEvents.push(e.detail));

        djust.liveViewInstance = djust.liveViewInstance || {};
        // Intercept liveViewInstance via window.djust.liveViewInstance.
        const mockWs = {
            sendEvent(eventName, payload) {
                sentReplays.push({ eventName, payload });
                // Simulate server push_event ack asynchronously.
                setTimeout(() => {
                    window.dispatchEvent(new window.CustomEvent('djust:push_event', {
                        detail: {
                            event: 'offline_queue:ack',
                            payload: {
                                mutation_id: payload.mutation_id,
                                event: payload.event,
                                status: 'applied',
                                version: sentReplays.length + 1,
                            },
                        },
                    }));
                }, 0);
                return Promise.resolve();
            },
        };
        djust.liveViewInstance = mockWs;
        djust.offlineQueue.setForceOffline(false);

        // Trigger reconnect flush: M1 replays at base_version=1 -> acks version=2,
        // so M2 (queued at base_version=1) chains forward to base_version=2!
        const result = await djust.offlineQueue.flush();
        expect(sentReplays.map((r) => r.eventName)).toEqual(['offline_replay', 'offline_replay']);
        expect(sentReplays.map((r) => r.payload.event)).toEqual(['toggle_like', 'add_note']);
        expect(sentReplays.map((r) => r.payload.base_version)).toEqual([1, 2]);
        expect(sentReplays[1].payload.params).toEqual({ _args: ['offline note'] });
        expect(result.replayed).toBe(2);
        expect(result.remaining).toBe(0);
        expect(syncedEvents.length).toBe(2);
        expect(badge.textContent).toBe('0');
        expect(djust.offlineQueue.getBaseVersion()).toBe(3);
    });

    it('rolls back held optimistic local writes on server offline_queue:conflict', async () => {
        const { window } = createDom(`
            <div dj-root dj-offline-queue data-dj-local='{"liked": false}'>
                <button id="like-btn"
                        data-dj-local-bind='{"aria-pressed": "liked"}'
                        aria-pressed="false"
                        dj-click="toggle_like">Like</button>
            </div>
        `);
        const { djust } = window;
        const btn = window.document.getElementById('like-btn');
        djust._localBindings.sync(window.document);
        djust.offlineQueue.configure({ events: ['toggle_like'], version: 1 });
        djust.offlineQueue.setForceOffline(true);

        const rollbacks = [];
        const conflicts = [];
        window.document.addEventListener('djust:local-rollback', (e) => rollbacks.push(e.detail));
        window.addEventListener('djust:offline-conflict', (e) => conflicts.push(e.detail));

        const guess = djust._localBindings.write(btn, { key: 'liked', optimistic: true }, true);
        expect(btn.getAttribute('aria-pressed')).toBe('true');

        const params = { item_id: 99, _targetElement: btn };
        djust._localBindings.claim(params, [guess]);
        await djust.handleEvent('toggle_like', params);

        const [stored] = await djust.offlineQueue.getPending();
        expect(stored.event).toBe('toggle_like');

        // Server rejects replay with conflict -> optimistic write MUST roll back to false!
        await djust.offlineQueue._handleServerOutcome('conflict', {
            mutation_id: stored.mutation_id,
            event: 'toggle_like',
            reason: 'version_mismatch',
            base_version: 1,
            current_version: 5,
            action: 'rollback',
        });

        expect(btn.getAttribute('aria-pressed')).toBe('false');
        expect(btn.classList.contains('dj-offline-pending')).toBe(false);
        expect(rollbacks).toEqual([{ key: 'liked', reason: 'conflict' }]);
        expect(conflicts.length).toBe(1);
        expect(conflicts[0].reason).toBe('version_mismatch');
        expect(djust.offlineQueue.getBaseVersion()).toBe(5);
        expect((await djust.offlineQueue.getPending()).length).toBe(0);
    });

    it('does not queue events that did not opt into offline queueing', () => {
        const { window } = createDom('<div dj-root><button id="pay" dj-click="charge_card">Pay</button></div>');
        const { djust } = window;
        const btn = window.document.getElementById('pay');
        djust.offlineQueue.setForceOffline(true);
        expect(djust.offlineQueue.isEligible('charge_card', btn)).toBe(false);
        expect(djust.offlineQueue.shouldQueue('charge_card', btn)).toBe(false);
    });

    it('service worker sync event broadcasts DJUST_OFFLINE_FLUSH to controlled clients', async () => {
        const posted = [];
        const listeners = {};
        const selfMock = {
            addEventListener(type, fn) { listeners[type] = fn; },
            skipWaiting: () => Promise.resolve(),
            clients: {
                claim: () => Promise.resolve(),
                matchAll: () => Promise.resolve([{ postMessage: (m) => posted.push(m) }]),
            },
        };
        vm.runInNewContext(SW_JS, { self: selfMock, module: { exports: {} } });

        expect(typeof listeners.sync).toBe('function');
        let awaited = null;
        listeners.sync({
            tag: 'djust-offline-queue',
            waitUntil: (p) => { awaited = p; },
        });
        await awaited;
        expect(posted).toEqual([{ type: 'DJUST_OFFLINE_FLUSH' }]);
    });
});
