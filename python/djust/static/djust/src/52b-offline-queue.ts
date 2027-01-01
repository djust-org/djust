import { isWSConnected } from './02-response-handler.ts';
import { liveViewWS } from './03-websocket.ts';
import { handleEvent } from './11-event-handler.ts';
import { slotIdFor } from './13b-view-slots.ts';

// ============================================================================
// Offline queue (#4531): keep a change made offline and send it later
// ============================================================================
//
// An element with dj-offline-queue="{{ offline_queue }}" (OfflineQueueMixin)
// names the events its controls may queue, the signed-in user and the version
// of the data on the page. The server renders it, so it is always the one that
// belongs to the page on screen.
//
// A queued event is stored in IndexedDB and, when the connection is back, sent
// again under its own name through handleEvent(), with `_offline` beside its
// parameters. So the server checks it like any other event. The answer is a
// `djust:offline-result` push event; an event the server refuses before that
// ends with its error.
//
// Events on window, for the application:
//   djust:offline-queued    {id, event, params, pending}
//   djust:offline-synced    {id, event, params, pending}
//   djust:offline-conflict  {id, event, params, pending, reason, message}
//     the change was not applied; `params` still holds what the user entered
//
// body[data-dj-offline-pending] holds the number of waiting changes, as does
// the text of each [data-dj-offline-queue-count].

(function () {
    interface Config { events: string[]; user: string; version: any; max_age: number }
    interface Change {
        seq?: number; id: string; event: string; params: Params; url: string;
        user: string; base: any; at: number; attempts: number;
    }
    interface Result { status: string; reason?: string; message?: string; version?: any }

    const DB = 'djust_offline_queue';
    const STORE = 'changes';
    const ANSWER_MS = 20000;
    const MAX_ATTEMPTS = 5;

    // Without IndexedDB (a private window in some browsers) the queue lasts as
    // long as the page.
    const memory: Change[] = [];
    let opening: Promise<IDBDatabase | null> | null = null;
    let flushing: Promise<void> | null = null;
    let retryTimer: any = null;
    let failures = 0;
    const waiting = new Map<string, (result: Result) => void>();
    // Ordinary HTTP events sent with an id, and the parameters they came with.
    const named = new Map<string, { change: Change; params: Params }>();

    const online = () => navigator.onLine !== false;
    const pageUrl = () => window.location.pathname + window.location.search;
    const newId = () => crypto.randomUUID?.() ||
        Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('');

    function configOf(element: Element | null): Config | null {
        try {
            const config = JSON.parse(element?.getAttribute('dj-offline-queue') || '');
            return Array.isArray(config?.events) && config.user ? config : null;
        } catch (_e) {
            return null;
        }
    }
    const pageConfig = () => configOf(document.querySelector('[dj-offline-queue]'));

    /** The configuration that lets this event be queued, or null. */
    function allows(event: string, serverParams: Params, params: Params) {
        const trigger = params._targetElement;
        // The queue is the page view's: not a component's, nor that of a view
        // embedded in the page or mounted beside it.
        if (!trigger?.closest || serverParams.component_id || serverParams.view_id ||
            params._slotId || slotIdFor(trigger)) return null;
        const config = configOf(trigger.closest('[dj-offline-queue]'));
        return config?.events.includes(event) ? config : null;
    }

    function open() {
        opening = opening || new Promise((resolve) => {
            try {
                const request = indexedDB.open(DB, 1);
                request.onupgradeneeded = () =>
                    request.result.createObjectStore(STORE, { keyPath: 'seq', autoIncrement: true });
                request.onsuccess = () => resolve(request.result);
                request.onerror = () => resolve(null);
            } catch (_e) {
                resolve(null);
            }
        });
        return opening;
    }

    /** Run `use` on the store and resolve with its request's result. */
    async function store(mode: IDBTransactionMode, use: (s: IDBObjectStore) => IDBRequest) {
        const db = await open();
        if (!db) return null;
        return new Promise<any>((resolve, reject) => {
            const tx = db.transaction(STORE, mode);
            const request = use(tx.objectStore(STORE));
            tx.oncomplete = () => resolve(request.result);
            tx.onerror = tx.onabort = () => reject(tx.error);
        });
    }

    async function all(): Promise<Change[]> {
        const stored = (await open()) ? await store('readonly', (s) => s.getAll()) : [];
        return stored.concat(memory);
    }

    async function add(change: Change) {
        try {
            if (await open()) {
                await store('readwrite', (s) => s.add(change));
                return;
            }
        } catch (err) {
            // Full, or the browser closed it: keep the change for this page.
            console.error('[djust] could not store an offline change', err);
        }
        memory.push(change);
    }

    async function update(change: Change, remove: boolean) {
        const at = memory.indexOf(change);
        if (at !== -1) {
            if (remove) memory.splice(at, 1);
        } else if (remove) {
            await store('readwrite', (s) => s.delete(change.seq!));
        } else {
            await store('readwrite', (s) => s.put(change));
        }
    }

    /** What is waiting for the user of this page, on any page of the site. */
    async function pending() {
        const user = pageConfig()?.user;
        return (await all()).filter((change) => change.user === user);
    }

    async function announce(name: string, change: Change, extra = {}) {
        const count = (await pending()).length;
        showCount(count);
        window.dispatchEvent(new CustomEvent(name, {
            detail: { id: change.id, event: change.event, params: change.params, pending: count, ...extra },
        }));
    }

    function showCount(count: number) {
        if (count) document.body.dataset.djOfflinePending = String(count);
        else delete document.body.dataset.djOfflinePending;
        document.querySelectorAll('[data-dj-offline-queue-count]').forEach((el) => {
            el.textContent = String(count);
        });
    }

    function build(config: Config, event: string, serverParams: Params): Change {
        // What JSON keeps is what an event sends; `_args` is the one private
        // name that belongs to the call itself.
        const sent: Params = JSON.parse(JSON.stringify(serverParams));
        return {
            id: newId(), event, url: pageUrl(), user: config.user, base: config.version ?? null,
            at: Date.now(), attempts: 0,
            params: Object.fromEntries(Object.entries(sent).filter(([k]) => k === '_args' || !k.startsWith('_'))),
        };
    }

    function queue(change: Change, params: Params) {
        window.djust._localBindings?.hold(params, 'offline:' + change.id);
        add(change).then(() => announce('djust:offline-queued', change));
    }

    /** Queue the event when the browser is offline. True when it was queued. */
    function takeOffline(event: string, serverParams: Params, params: Params) {
        const config = online() ? null : allows(event, serverParams, params);
        if (!config) return false;
        queue(build(config, event, serverParams), params);
        return true;
    }

    /** Give an event about to go out over HTTP the id its queued copy would carry. */
    function name(event: string, serverParams: Params, params: Params) {
        const config = allows(event, serverParams, params);
        if (!config) return;
        const change = build(config, event, serverParams);
        // An entry goes with the answer; one whose request was refused stays.
        if (named.size > 50) named.clear();
        named.set(change.id, { change, params });
        serverParams._offline = { id: change.id, user: change.user, base: null };
    }

    /** Queue a named event after all: its request failed, or may not run yet. */
    function keep(id: string) {
        const sent = named.get(id);
        if (!sent) return;
        named.delete(id);
        queue(sent.change, sent.params);
        retryLater();
    }

    /** The server's answer to a change, or to an HTTP event that carried an id. */
    function answered(result: Result & { id: string }) {
        const settle = waiting.get(result.id);
        const sent = named.get(result.id);
        if (settle) {
            settle(result);
        } else if (result.status === 'retry') {
            keep(result.id);
        } else if (sent) {
            named.delete(result.id);
            if (result.status === 'rejected') conflict(sent.change, result);
        }
    }

    function conflict(change: Change, result: Result) {
        return announce('djust:offline-conflict', change,
            { reason: result.reason || 'error', message: result.message || '' });
    }

    async function finish(change: Change, result: Result | null) {
        await update(change, true);
        window.djust._localBindings?.settle('offline:' + change.id, result ? 'conflict' : 'ok');
        await (result ? conflict(change, result) : announce('djust:offline-synced', change));
    }

    /** Send one change and resolve with the server's answer to it. */
    function send(change: Change, base: any) {
        return new Promise<Result>((resolve) => {
            const timer = setTimeout(() => settle({ status: 'timeout' }), ANSWER_MS);
            const settle = (result: Result) => {
                clearTimeout(timer);
                waiting.delete(change.id);
                resolve(result);
            };
            waiting.set(change.id, settle);
            let sent = false;
            handleEvent(change.event, {
                ...change.params,
                _offline: { id: change.id, user: change.user, base },
                _skipLoading: true,
                _onRequest: (outcome: Promise<any>) => {
                    sent = true;
                    // `ok` says that the event ran; the push event says how.
                    outcome.then((o) => o.status !== 'ok' && settle({
                        status: o.status, reason: o.error?.code, message: o.error?.message,
                    }));
                },
            }, true).finally(() => { if (!sent) settle({ status: 'cancelled' }); });
        });
    }

    function retryLater() {
        clearTimeout(retryTimer);
        retryTimer = setTimeout(flush, Math.min(60000, 2000 * 2 ** failures++));
    }

    async function drain() {
        const config = pageConfig();
        if (!config || !online()) return;
        // Version the user saw -> version after this queue's own change to it:
        // the second of two offline changes is not in conflict with the first.
        const own = new Map<string, any>();
        for (const change of await all()) {
            if (change.user !== config.user) continue;
            if (Date.now() - change.at > config.max_age * 1000) {
                await finish(change, { status: 'rejected', reason: 'expired' });
                continue;
            }
            // A change belongs to the page it was made on: another view has
            // another handler, and another record.
            if (change.url !== pageUrl()) continue;
            const seen = JSON.stringify(change.base);
            const result = await send(change, own.has(seen) ? own.get(seen) : change.base);
            if (result.status === 'applied' || result.status === 'duplicate') {
                if (result.version != null) own.set(seen, result.version);
                failures = 0;
                await finish(change, null);
            } else if (result.reason === 'different_user') {
                // Signed in as someone else since the page was rendered: the
                // change stays until its own user is back.
                return;
            } else if (result.status === 'rejected' || result.reason === 'permission_denied') {
                await finish(change, result);
            } else {
                // No clear answer, or "later". The ones behind it wait, since
                // they may build on it. Only an answer counts as an attempt.
                if (result.status === 'retry' || result.status === 'error') change.attempts += 1;
                if (change.attempts < MAX_ATTEMPTS) {
                    await update(change, false);
                    retryLater();
                    return;
                }
                await finish(change, result);
            }
        }
    }

    /** Send what waits for this page. One tab at a time. */
    function flush(): Promise<void> {
        clearTimeout(retryTimer);
        flushing = flushing || (navigator.locks
            ? navigator.locks.request(DB, { ifAvailable: true }, (lock) => (lock ? drain() : retryLater()))
            : drain()
        ).catch((err: any) => {
            console.error('[djust] offline queue:', err);
        }).finally(() => { flushing = null; });
        return flushing!;
    }

    /** Send soon; a page on a socket waits a moment for it to come back first. */
    function connectionBack() {
        failures = 0;
        if (liveViewWS && liveViewWS.httpOnly !== true && !isWSConnected()) retryLater();
        else flush();
    }

    window.addEventListener('djust:push_event', (e) => {
        const { event, payload } = (e as CustomEvent).detail || {};
        if (event === 'djust:offline-result' && payload) answered(payload);
    });
    window.addEventListener('online', connectionBack);
    document.addEventListener('djust:ws-reconnected', connectionBack);
    // A page reached without a reload may have changes of its own waiting. They
    // go out a moment later, when that page is mounted.
    document.addEventListener('djust:path-changed', () => {
        failures = 0;
        retryLater();
    });

    window.djust.offlineQueue = {
        takeOffline, name, keep, flush, pending,
        /** Forget every stored change of this browser, for example at logout. */
        clear: async () => {
            memory.length = 0;
            if (await open()) await store('readwrite', (s) => s.clear());
            showCount(0);
        },
    };

    // What an earlier visit to this page left.
    pending().then((changes) => {
        showCount(changes.length);
        if (changes.length) connectionBack();
    }).catch((err) => console.error('[djust] offline queue:', err));
})();
