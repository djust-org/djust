// IndexedDB Offline Mutation Queue & Reconnect Replay (#4531)
(function () {
    const DB = 'djust_offline_queue', STORE = 'mutations', SYNC_TAG = 'djust-offline-queue';
    const MAX_ATTEMPTS = 5, TIMEOUT_MS = 15000;
    let dbP = null, memFallback = false, memSeq = 0, baseVersion = null, flushing = null, seqFb = 0, forceOffline = false;
    const mem = [], allowed = new Set(), inFlight = new Map(), pendingEls = new Map();

    const withResolvers = () => {
        if (typeof Promise.withResolvers === 'function') return Promise.withResolvers();
        let resolve, reject;
        const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
        return { promise, resolve, reject };
    };
    const genId = () => (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function')
        ? crypto.randomUUID() : 'dj-mut-' + Date.now().toString(36) + '-' + (++seqFb).toString(36);
    const pageUrl = () => (typeof window !== 'undefined' && window.location)
        ? (window.location.pathname || '/') + (window.location.search || '') : '/';
    const isOffline = () => forceOffline || (typeof navigator !== 'undefined' && navigator.onLine === false);
    const emit = (name, detail) => {
        if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent(name, { detail }));
    };

    function normalizeParams(params) {
        if (!params || typeof params !== 'object') return {};
        try {
            const wire = JSON.parse(JSON.stringify(params));
            if (!wire || typeof wire !== 'object' || Array.isArray(wire)) return {};
            const out = {};
            for (const k of Object.keys(wire)) {
                // eslint-disable-next-line security/detect-object-injection
                if (k === '_args' || !k.startsWith('_')) out[k] = wire[k];
            }
            return out;
        } catch (_e) { return {}; }
    }

    function parseAttr(raw) {
        if (raw == null) return null;
        const s = String(raw).trim();
        if (s === '' || s === 'true' || s === '1') return true;
        if (s === 'false' || s === '0') return false;
        return s.split(',').map((x) => x.trim()).filter(Boolean);
    }

    function isEligible(ev, el) {
        if (!ev || typeof ev !== 'string' || ev.startsWith('_') || ev === 'offline_replay') return false;
        if (allowed.has(ev)) return true;
        const holder = el && typeof el.closest === 'function' ? el.closest('[dj-offline-queue]') : null;
        if (!holder) return false;
        const parsed = parseAttr(holder.getAttribute('dj-offline-queue'));
        return parsed === true || (Array.isArray(parsed) && parsed.indexOf(ev) !== -1);
    }
    const shouldQueue = (ev, el) => isEligible(ev, el) && isOffline();

    function openDB() {
        if (memFallback) return Promise.resolve(null);
        if (dbP) return dbP;
        if (typeof indexedDB === 'undefined') { memFallback = true; return Promise.resolve(null); }
        dbP = new Promise((resolve) => {
            try {
                const req = indexedDB.open(DB, 1);
                req.onupgradeneeded = (e) => {
                    const db = e.target.result;
                    if (!db.objectStoreNames.contains(STORE)) {
                        const s = db.createObjectStore(STORE, { keyPath: 'seq', autoIncrement: true });
                        s.createIndex('by_mutation_id', 'mutation_id', { unique: true });
                        s.createIndex('by_url', 'url', { unique: false });
                    }
                };
                req.onsuccess = () => resolve(req.result);
                req.onerror = () => { memFallback = true; resolve(null); };
            } catch (_e) { memFallback = true; resolve(null); }
        });
        return dbP;
    }

    async function storeTx(mode, fn, fallback) {
        const db = await openDB();
        if (!db) return fallback();
        return new Promise((resolve) => {
            const tx = db.transaction([STORE], mode);
            let out;
            fn(tx.objectStore(STORE), (v) => { out = v; });
            tx.oncomplete = () => resolve(out);
            tx.onerror = () => resolve(out);
        });
    }

    const storeAdd = (rec) => storeTx('readwrite',
        (s, set) => { s.add(rec).onsuccess = (e) => set(Object.assign({ seq: e.target.result }, rec)); },
        () => { const c = Object.assign({ seq: ++memSeq }, rec); mem.push(c); return c; });
    const storeAll = () => storeTx('readonly',
        (s, set) => { s.getAll().onsuccess = (e) => set((Array.isArray(e.target.result) ? e.target.result : []).sort((a, b) => (a.seq || 0) - (b.seq || 0))); },
        () => mem.slice()).then((r) => r || []);
    const storeDel = (id) => storeTx('readwrite',
        (s) => { s.index('by_mutation_id').getKey(id).onsuccess = (e) => { if (e.target.result !== undefined) s.delete(e.target.result); }; },
        () => { const i = mem.findIndex((r) => r.mutation_id === id); if (i !== -1) mem.splice(i, 1); });
    const storePut = (rec) => storeTx('readwrite',
        (s) => { s.put(rec); },
        () => { const i = mem.findIndex((r) => r.mutation_id === rec.mutation_id); if (i !== -1) mem.splice(i, 1, Object.assign({}, rec)); });
    const storeClear = () => storeTx('readwrite', (s) => { s.clear(); }, () => { mem.length = 0; });

    async function syncUI() {
        const count = (await storeAll()).length;
        if (typeof document !== 'undefined' && document.body) {
            if (count > 0) document.body.dataset.djOfflinePending = String(count);
            else delete document.body.dataset.djOfflinePending;
            document.querySelectorAll('[data-dj-offline-queue-count]').forEach((el) => {
                if (el.textContent !== String(count)) el.textContent = String(count);
            });
        }
        return count;
    }

    function registerSync() {
        if (typeof navigator !== 'undefined' && navigator.serviceWorker && navigator.serviceWorker.ready) {
            navigator.serviceWorker.ready.then((r) => r && r.sync && r.sync.register(SYNC_TAG)).catch(() => {});
        }
    }

    function clearEl(id) {
        const el = pendingEls.get(id);
        if (el) { pendingEls.delete(id); if (el.classList) el.classList.remove('dj-offline-pending'); }
    }

    function settleLocal(id, status) {
        const lb = window.djust && window.djust._localBindings;
        if (lb && typeof lb.settle === 'function') lb.settle('offline:' + id, status);
    }

    async function enqueue(ev, serverParams, opts) {
        opts = opts || {};
        const id = opts.mutationId || genId();
        const rec = {
            mutation_id: id, event: ev, params: normalizeParams(serverParams),
            url: opts.url || pageUrl(),
            base_version: opts.baseVersion !== undefined ? opts.baseVersion : baseVersion,
            queued_at: Date.now() / 1000, attempts: 0,
        };
        const lb = window.djust && window.djust._localBindings;
        if (lb && typeof lb.hold === 'function' && opts.rawParams) lb.hold(opts.rawParams, 'offline:' + id);
        if (opts.triggerElement) {
            pendingEls.set(id, opts.triggerElement);
            if (opts.triggerElement.classList) opts.triggerElement.classList.add('dj-offline-pending');
        }
        const stored = await storeAdd(rec);
        const pendingCount = await syncUI();
        registerSync();
        emit('djust:offline-queued', { mutationId: id, event: ev, params: rec.params, baseVersion: rec.base_version, pendingCount });
        return stored;
    }

    function resolveInFlight(id, outcome) {
        const entry = inFlight.get(id);
        if (entry) { clearTimeout(entry.timer); inFlight.delete(id); entry.resolve(outcome); }
    }

    async function handleOutcome(kind, payload) {
        const d = payload || {}, id = d.mutation_id;
        if (!id) return;
        if (kind === 'ack') {
            if (d.version !== undefined) baseVersion = d.version;
            await storeDel(id);
            settleLocal(id, 'ok');
            clearEl(id);
            const pendingCount = await syncUI();
            emit('djust:offline-synced', { mutationId: id, event: d.event, status: d.status || 'applied', version: d.version, pendingCount });
            return resolveInFlight(id, { status: 'ack', payload: d });
        }
        if (kind === 'conflict') {
            if (d.current_version !== undefined) baseVersion = d.current_version;
            await storeDel(id);
            settleLocal(id, 'conflict');
            clearEl(id);
            const pendingCount = await syncUI();
            emit('djust:offline-conflict', {
                mutationId: id, event: d.event, reason: d.reason || 'conflict', message: d.message || '',
                baseVersion: d.base_version, currentVersion: d.current_version, action: d.action || 'rollback', pendingCount,
            });
            return resolveInFlight(id, { status: 'conflict', payload: d });
        }
        if (kind === 'retry') {
            if (d.current_version !== undefined) baseVersion = d.current_version;
            const found = (await storeAll()).find((r) => r.mutation_id === id);
            if (found) {
                found.attempts = (found.attempts || 0) + 1;
                if (found.attempts >= MAX_ATTEMPTS) {
                    await storeDel(id); settleLocal(id, 'conflict'); clearEl(id); await syncUI();
                } else {
                    await storePut(found);
                }
            }
            resolveInFlight(id, { status: 'retry', payload: d });
        }
    }

    function sendReplay(rec, ver) {
        const t = globalThis.djust && (globalThis.djust.liveViewInstance || globalThis.djust.ws);
        if (!t || typeof t.sendEvent !== 'function') return null;
        return t.sendEvent('offline_replay', {
            mutation_id: rec.mutation_id, event: rec.event, params: rec.params || {},
            base_version: ver !== undefined ? ver : rec.base_version, queued_at: rec.queued_at || 0,
        }, null, null) || null;
    }

    async function flush() {
        if (flushing) return flushing;
        if (isOffline()) return { replayed: 0, conflicts: 0, remaining: (await storeAll()).length };
        flushing = (async () => {
            let replayed = 0, conflicts = 0;
            const chain = new Map(), url = pageUrl();
            for (const rec of (await storeAll()).filter((r) => r.url === url)) {
                if (isOffline()) break;
                const ver = (rec.base_version != null && chain.has(rec.base_version))
                    ? chain.get(rec.base_version) : rec.base_version;
                const gate = withResolvers();
                const timer = setTimeout(() => {
                    if (inFlight.delete(rec.mutation_id)) gate.resolve({ status: 'timeout' });
                }, TIMEOUT_MS);
                inFlight.set(rec.mutation_id, { resolve: gate.resolve, reject: gate.reject, timer });
                const sent = sendReplay(rec, ver);
                if (!sent) { clearTimeout(timer); inFlight.delete(rec.mutation_id); break; }
                let out;
                try {
                    out = await Promise.race([gate.promise, Promise.resolve(sent).then(() => gate.promise)]);
                } catch (_e) { clearTimeout(timer); inFlight.delete(rec.mutation_id); break; }
                if (!out || out.status === 'timeout') break;
                if (out.status === 'ack') {
                    replayed += 1;
                    if (rec.base_version != null && out.payload && out.payload.version !== undefined) {
                        chain.set(rec.base_version, out.payload.version);
                    }
                } else if (out.status === 'conflict') conflicts += 1;
                else if (out.status === 'retry') break;
            }
            return { replayed, conflicts, remaining: await syncUI() };
        })();
        try { return await flushing; } finally { flushing = null; }
    }

    function configure(cfg) {
        if (!cfg || typeof cfg !== 'object') return;
        if (Array.isArray(cfg.events)) {
            allowed.clear();
            cfg.events.forEach((e) => { if (typeof e === 'string' && e && !e.startsWith('_')) allowed.add(e); });
        }
        if (cfg.version !== undefined) baseVersion = cfg.version;
    }

    if (typeof window !== 'undefined') {
        window.addEventListener('djust:push_event', (e) => {
            const d = e && e.detail;
            if (!d || typeof d.event !== 'string') return;
            if (d.event === 'offline_queue:config') { configure(d.payload); flush(); }
            else if (d.event === 'offline_queue:ack') handleOutcome('ack', d.payload);
            else if (d.event === 'offline_queue:conflict') handleOutcome('conflict', d.payload);
            else if (d.event === 'offline_queue:retry') handleOutcome('retry', d.payload);
        });
        window.addEventListener('online', () => { flush(); });
    }
    if (typeof document !== 'undefined') document.addEventListener('djust:ws-reconnected', () => { flush(); });
    if (typeof navigator !== 'undefined' && navigator.serviceWorker && typeof navigator.serviceWorker.addEventListener === 'function') {
        navigator.serviceWorker.addEventListener('message', (e) => {
            if (e && e.data && e.data.type === 'DJUST_OFFLINE_FLUSH') flush();
        });
    }

    globalThis.djust = globalThis.djust || {};
    const api = {
        enqueue, flush, configure, isEligible, shouldQueue, getPending: storeAll,
        clear: async () => { await storeClear(); await syncUI(); },
        getBaseVersion: () => baseVersion,
        setForceOffline: (v) => { forceOffline = !!v; },
        _handleServerOutcome: handleOutcome,
    };
    const held = globalThis.djust._offlineQueueInitialConfig;
    if (held) { delete globalThis.djust._offlineQueueInitialConfig; configure(held); }
    globalThis.djust.offlineQueue = api;
    if (typeof window !== 'undefined') window.djust.offlineQueue = api;
    syncUI();
})();
