// ============================================================================
// File Upload Support
// ============================================================================
// Handles: file selection, chunked binary WebSocket upload, progress tracking,
// image previews, and drag-and-drop zones.
//
// Template directives:
//   dj-upload="name"         — file input bound to upload slot
//   dj-upload-drop="name"    — drop zone for drag-and-drop
//   dj-upload-preview="name" — container for image previews
//   dj-upload-progress="name"— container for progress bars. If it already holds
//                              a progress bar (e.g. {% theme_progress %}), that
//                              bar is bound to the running upload; if it is
//                              empty the client renders a <progress> per file.


import { isWSConnected } from './02-response-handler.ts';
import { liveViewWS } from './03-websocket.ts';
import { slotFrameFields, slotIdFor } from './13b-view-slots.ts';
(function() {


    // Frame types matching server protocol
    const FRAME_CHUNK    = 0x01;
    const FRAME_COMPLETE = 0x02;
    const FRAME_CANCEL   = 0x03;

    // Each chunk is sent as a binary frame with a 21-byte header prepended
    // (1 type + 16 upload-ref UUID + 4 chunk index — see buildFrame). The
    // default PAYLOAD must stay under the default max_message_size (65536), or
    // a brand-new project using only default settings fails uploads with
    // "Message too large (65557 bytes)" — exactly 64*1024 + 21 (#1993). 63 KiB
    // leaves comfortable headroom: 63*1024 + 21 = 64533 < 65536.
    const FRAME_HEADER_BYTES = 21; // keep in sync with buildFrame()
    const DEFAULT_CHUNK_SIZE = 63 * 1024; // 64512 B payload + 21 B header < 65536

    // Active uploads: ref -> { file, config, chunkIndex, resolve, reject }
    const activeUploads = new Map();

    // Upload configs from server mount response
    let uploadConfigs: Params = {};

    // ========================================================================
    // Resumable upload persistence (ADR-010, #821)
    // ========================================================================
    //
    // When a slot is configured with resumable=True the client keeps a
    // small record in IndexedDB keyed by file "hint" (name + size +
    // lastModified — a poor-man's fingerprint that survives within a
    // single browser session without requiring full-file hashing on
    // upload start).
    //
    // The page resumes with uploadFile(file, slot, {resumeRef}): the client
    // sends `upload_resume` with the saved ref; server replies with
    // bytes_received + chunks_received and the client seeks past them. A lost
    // connection ends the running upload (see connectionLost) and keeps its
    // record. Without IndexedDB (private mode, old browser) no record is kept.

    const RESUMABLE_DB_NAME = 'djust_uploads';
    const RESUMABLE_STORE_NAME = 'pending';
    const RESUMABLE_DB_VERSION = 1;
    let _resumableDbPromise: any = null;

    function _hasIndexedDB() {
        try {
            return typeof indexedDB !== 'undefined' && indexedDB !== null;
        } catch (_) {
            return false;
        }
    }

    /**
     * Open (or lazily create) the IndexedDB backing the resumable
     * upload cache. Returns a Promise<IDBDatabase|null> — null on
     * failure (private mode, SecurityError, etc.) so callers can
     * degrade gracefully to in-memory.
     */
    function openResumableDb() {
        if (!_hasIndexedDB()) return Promise.resolve(null);
        if (_resumableDbPromise) return _resumableDbPromise;
        _resumableDbPromise = new Promise((resolve) => {
            let req;
            try {
                req = indexedDB.open(RESUMABLE_DB_NAME, RESUMABLE_DB_VERSION);
            } catch (_err) {
                resolve(null);
                return;
            }
            req.onupgradeneeded = (ev) => {
                const db = (ev.target as IDBOpenDBRequest).result;
                if (!db.objectStoreNames.contains(RESUMABLE_STORE_NAME)) {
                    db.createObjectStore(RESUMABLE_STORE_NAME, { keyPath: 'fileHint' });
                }
            };
            req.onsuccess = (ev) => resolve((ev.target as IDBOpenDBRequest).result);
            req.onerror = () => resolve(null);
            req.onblocked = () => resolve(null);
        });
        return _resumableDbPromise;
    }

    /**
     * Build a file "hint" key — not a cryptographic hash, just a
     * best-effort fingerprint. Good enough to spot "is this the same
     * file the user selected last session?" without reading bytes.
     */
    function fileHintKey(file: File) {
        if (!file) return null;
        const name = file.name || '';
        const size = Number(file.size || 0);
        const lm = Number(file.lastModified || 0);
        return `${name}|${size}|${lm}`;
    }

    async function saveResumableRecord(record: any) {
        const db = await openResumableDb();
        if (!db) return false;
        return new Promise((resolve) => {
            try {
                const tx = db.transaction(RESUMABLE_STORE_NAME, 'readwrite');
                tx.objectStore(RESUMABLE_STORE_NAME).put(record);
                tx.oncomplete = () => resolve(true);
                tx.onerror = () => resolve(false);
                tx.onabort = () => resolve(false);
            } catch (_) {
                resolve(false);
            }
        });
    }

    async function loadResumableRecord(fileHint: any) {
        const db = await openResumableDb();
        if (!db) return null;
        return new Promise((resolve) => {
            try {
                const tx = db.transaction(RESUMABLE_STORE_NAME, 'readonly');
                const req = tx.objectStore(RESUMABLE_STORE_NAME).get(fileHint);
                req.onsuccess = () => resolve(req.result || null);
                req.onerror = () => resolve(null);
            } catch (_) {
                resolve(null);
            }
        });
    }

    async function deleteResumableRecord(fileHint: any) {
        const db = await openResumableDb();
        if (!db) return false;
        return new Promise((resolve) => {
            try {
                const tx = db.transaction(RESUMABLE_STORE_NAME, 'readwrite');
                tx.objectStore(RESUMABLE_STORE_NAME).delete(fileHint);
                tx.oncomplete = () => resolve(true);
                tx.onerror = () => resolve(false);
            } catch (_) {
                resolve(false);
            }
        });
    }

    async function listResumableRecords() {
        const db = await openResumableDb();
        if (!db) return [];
        return new Promise((resolve) => {
            try {
                const tx = db.transaction(RESUMABLE_STORE_NAME, 'readonly');
                const req = tx.objectStore(RESUMABLE_STORE_NAME).getAll();
                req.onsuccess = () => resolve(req.result || []);
                req.onerror = () => resolve([]);
            } catch (_) {
                resolve([]);
            }
        });
    }

    /**
     * Initialize upload configs from server mount data.
     * Called when mount response includes upload configuration.
     */
    function setUploadConfigs(configs: Params) {
        uploadConfigs = configs || {};
        if (globalThis.djustDebug) console.log('[Upload] Configs loaded:', Object.keys(uploadConfigs));
    }

    /**
     * Generate a UUID v4 as bytes (Uint8Array of 16 bytes).
     */
    function uuidBytes() {
        const bytes = new Uint8Array(16);
        crypto.getRandomValues(bytes);
        bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
        bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant 1
        return bytes;
    }

    /**
     * Convert UUID bytes to string format.
     */
    function uuidToString(bytes: Uint8Array) {
        const hex = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
        return [
            hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16),
            hex.slice(16, 20), hex.slice(20)
        ].join('-');
    }

    /**
     * Build a binary upload frame.
     * @param {number} frameType - FRAME_CHUNK, FRAME_COMPLETE, or FRAME_CANCEL
     * @param {Uint8Array} refBytes - 16-byte UUID
     * @param {ArrayBuffer|null} payload - Chunk data (for FRAME_CHUNK)
     * @param {number} chunkIndex - Chunk index (for FRAME_CHUNK)
     * @returns {ArrayBuffer}
     */
    function buildFrame(frameType: number, refBytes: Uint8Array, payload?: ArrayBuffer|null, chunkIndex?: number): ArrayBuffer {
        if (frameType === FRAME_CHUNK && payload) {
            const header = new Uint8Array(FRAME_HEADER_BYTES); // 1 + 16 + 4
            header[0] = frameType;
            header.set(refBytes, 1);
            const view = new DataView(header.buffer);
            view.setUint32(17, chunkIndex!, false); // big-endian
            const frame = new Uint8Array(FRAME_HEADER_BYTES + payload.byteLength);
            frame.set(header);
            frame.set(new Uint8Array(payload), FRAME_HEADER_BYTES);
            return frame.buffer;
        } else {
            // COMPLETE or CANCEL: just type + ref
            const frame = new Uint8Array(17);
            frame[0] = frameType;
            frame.set(refBytes, 1);
            return frame.buffer;
        }
    }

    /**
     * Parse a UUID string back into its 16-byte representation.
     * Used when resuming an upload — we have the ref string but need
     * the bytes for binary frames.
     */
    function uuidStringToBytes(s: any) {
        const hex = String(s || '').replace(/-/g, '');
        if (hex.length !== 32) return null;
        const bytes = new Uint8Array(16);
        for (let i = 0; i < 16; i++) {
            // eslint-disable-next-line security/detect-object-injection
            bytes[i] = parseInt(hex.substr(i * 2, 2), 16);
        }
        return bytes;
    }

    // Per socket: the frames the server's upload rate limit still allows.
    // Past the limit the server stops the upload, so a fast link must wait. Half
    // of the burst and 90% of the rate leave room for frames that arrive bunched.
    const frameBudgets = new WeakMap();

    /** Take one upload frame from the socket's budget; else the ms until there is one. */
    function frameDelay(ws: any, socket: WebSocket) {
        const limits = ws.uploadLimits || {};
        const rate = (typeof limits.rate === 'number' ? limits.rate : 200) * 0.9;
        const burst = Math.max(1, (typeof limits.burst === 'number' ? limits.burst : 400) / 2);
        // A server that refills nothing: waiting would not help.
        if (!(rate > 0)) return 0;
        const now = performance.now();
        const budget = frameBudgets.get(socket) || { frames: burst, at: now };
        budget.frames = Math.min(burst, budget.frames + (now - budget.at) / 1000 * rate);
        budget.at = now;
        frameBudgets.set(socket, budget);
        // Capped: a very low rate would pass setTimeout's limit and fire at once.
        if (budget.frames < 1) return Math.min(1000, Math.ceil((1 - budget.frames) / rate * 1000));
        budget.frames -= 1;
        return 0;
    }

    /**
     * Upload a single file via chunked binary WebSocket frames.
     *
     * Options (all optional):
     *   - resumeRef / resumeRefBytes — previously saved upload_id to
     *     resume. When present, the client skips `upload_register` and
     *     sends `upload_resume` first; the server replies with
     *     bytes_received and the client seeks past the already-
     *     uploaded chunks.
     *   - resumable — when true, the client persists a record to
     *     IndexedDB so it can resume after a tab reload.
     *   - targetId — the container (`data-djust-target`) of the view the
     *     upload input belongs to, when it is not the page view (#3252). Its
     *     `upload_register` / `upload_resume` frames are addressed to that
     *     view; the binary chunk, complete and cancel frames carry the upload's
     *     ref, which the server resolves to the view that registered it.
     */
    async function uploadFile(ws: any, uploadName: string, file: File, config: Params, opts: Params) {
        opts = opts || {};
        const chunkSize = (config && config.chunk_size) || DEFAULT_CHUNK_SIZE;
        const isResumable = !!(opts.resumable || (config && config.resumable));
        const slotFields = slotFrameFields(opts.targetId || null);
        // An upload belongs to the connection it was registered on.
        const socket = ws && ws.ws;
        const requireSocket = () => {
            if (!socket || ws.ws !== socket || socket.readyState !== WebSocket.OPEN) throw new Error(NOT_SENT);
        };
        requireSocket();

        let refBytes: Uint8Array;
        let ref: string;
        let startOffset = 0;
        let startChunkIndex = 0;

        if (opts.resumeRef) {
            ref = opts.resumeRef;
            refBytes = uuidStringToBytes(ref) || uuidBytes();
        } else {
            refBytes = uuidBytes();
            ref = uuidToString(refBytes);
        }

        const fileHint = fileHintKey(file);

        // Resumable path: try to resume first.
        if (opts.resumeRef) {
            const resumePayload: any = await sendResumeAndWait(ws, ref, slotFields);
            requireSocket();
            if (resumePayload && resumePayload.status === 'resumed') {
                startOffset = Number(resumePayload.bytes_received || 0);
                if (startOffset > file.size) startOffset = file.size;
                startChunkIndex = Math.floor(startOffset / chunkSize);
                if (globalThis.djustDebug) {
                    console.log('[Upload] Resuming %s at %d bytes', String(file.name), startOffset);
                }
            } else {
                // not_found or locked — fall back to a fresh register.
                if (fileHint) deleteResumableRecord(fileHint);
                refBytes = uuidBytes();
                ref = uuidToString(refBytes);
            }
        }

        // Fresh (or fallback) registration.
        if (startOffset === 0) {
            ws.sendMessage({
                type: 'upload_register',
                upload_name: uploadName,
                ref: ref,
                client_name: file.name,
                client_type: file.type,
                client_size: file.size,
                resumable: isResumable,
                ...slotFields,
            });
        }

        if (isResumable && fileHint) {
            saveResumableRecord({
                fileHint,
                ref,
                uploadName,
                clientName: file.name,
                clientSize: file.size,
                savedAt: Date.now(),
                targetId: opts.targetId || null,
            });
        }

        attachProgressUI(uploadName, ref, file);

        return new Promise((resolve, reject) => {
            activeUploads.set(ref, {
                ws, file, config, uploadName, refBytes, resolve, reject,
                chunkIndex: startChunkIndex, sent: startOffset,
                resumable: isResumable, fileHint,
            });

            // Read file and send chunks
            const reader = new FileReader();
            reader.onload = function() {
                const buffer: any = reader.result;
                let offset = startOffset;
                let chunkIndex = startChunkIndex;

                function sendNextChunk() {
                    // Settled meanwhile (cancelled, failed, timed out on the
                    // server, #4118, or the connection was lost): send nothing more.
                    if (!activeUploads.has(ref)) return;
                    const delay = frameDelay(ws, socket);
                    if (delay > 0) {
                        setTimeout(sendNextChunk, delay);
                        return;
                    }
                    if (offset >= buffer!.byteLength) {
                        // All chunks sent — send complete frame
                        const completeFrame = buildFrame(FRAME_COMPLETE, refBytes);
                        socket.send(completeFrame);
                        return;
                    }

                    const end = Math.min(offset + chunkSize, buffer!.byteLength);
                    const chunk = buffer!.slice(offset, end);
                    const frame = buildFrame(FRAME_CHUNK, refBytes, chunk, chunkIndex);
                    socket.send(frame);

                    const upload = activeUploads.get(ref);
                    if (upload) {
                        upload.sent = end;
                        upload.chunkIndex = chunkIndex + 1;
                    }

                    offset = end;
                    chunkIndex++;

                    // Small delay to avoid overwhelming the WebSocket
                    if (socket.bufferedAmount > chunkSize * 4) {
                        setTimeout(sendNextChunk, 10);
                    } else {
                        sendNextChunk();
                    }
                }

                sendNextChunk();
            };

            reader.onerror = function() {
                reject(new Error('Failed to read file: ' + file.name));
                activeUploads.delete(ref);
            };

            reader.readAsArrayBuffer(file);
        });
    }

    /**
     * Pending promises for in-flight `upload_resume` handshakes —
     * resolved when the server replies with `upload_resumed`.
     */
    const pendingResumes = new Map();

    /**
     * Send `upload_resume` and return a Promise that resolves with the
     * server's `upload_resumed` payload. Times out after 5 s so a
     * silent server doesn't stall the upload forever.
     */
    function sendResumeAndWait(ws: any, ref: any, slotFields: any) {
        return new Promise((resolve) => {
            let done = false;
            const timer = setTimeout(() => {
                if (done) return;
                done = true;
                pendingResumes.delete(ref);
                resolve(null);
            }, 5000);
            pendingResumes.set(ref, (payload: Params) => {
                if (done) return;
                done = true;
                clearTimeout(timer);
                pendingResumes.delete(ref);
                resolve(payload);
            });
            try {
                ws.sendMessage({ type: 'upload_resume', ref, ...(slotFields || {}) });
            } catch (_err) {
                if (!done) {
                    done = true;
                    clearTimeout(timer);
                    pendingResumes.delete(ref);
                    resolve(null);
                }
            }
        });
    }

    /**
     * Handle `upload_resumed` messages delivered by the WS frame
     * handler. Exposed as `window.djust.uploads.handleResumed` so
     * 03-websocket.ts can call it without creating a circular import.
     *
     * Security: `data` arrives from the WebSocket wire, so `data.ref`
     * is attacker-controlled. We only dispatch when:
     *   1. `ref` is a non-empty string (no lookup-by-object tricks);
     *   2. `pending` is a function we placed in the Map ourselves
     *      (validated via `typeof` — a Map.get() that misses returns
     *      undefined, never a prototype method from the Map class).
     * This prevents a malicious server from steering `pending(data)`
     * into an unintended dispatch.
     */
    function handleUploadResumed(data: ServerFrame) {
        if (!data || typeof data.ref !== 'string' || data.ref.length === 0) {
            return;
        }
        const pending = pendingResumes.get(data.ref);
        if (typeof pending === 'function') {
            pending(data);
        }
    }

    /**
     * Upload a single file DIRECTLY to a pre-signed URL (e.g. S3 PUT).
     *
     * Used by the "mode: 'presigned'" flow (#820): the server signs a
     * PUT URL and returns it as an upload spec; the client streams
     * bytes straight to the object store, bypassing the djust
     * WebSocket entirely. Progress is reported via XHR upload events
     * (fetch streams still don't expose upload progress in 2026).
     *
     * @param {Object} spec - { url, key, fields } from server
     * @param {File}   file - the file to PUT
     * @param {Object} hooks - { onProgress(percent), onComplete(result), onError(err) }
     * @returns {Promise<{ key: string, status: number }>}
     */
    function uploadFilePresigned(spec: Params, file: File, hooks: Params): Promise<{ key: string; status: number; }> {
        return new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest();
            xhr.open('PUT', spec.url, true);

            // Apply server-specified fields as request headers. Content-Type
            // MUST match what was passed at presign time or S3 returns 403.
            const fields = (spec && spec.fields) || {};
            for (const name of Object.keys(fields)) {
                // eslint-disable-next-line security/detect-object-injection
                try { xhr.setRequestHeader(name, fields[name]); } catch (_) { /* ignore */ }
            }

            if (xhr.upload) {
                xhr.upload.onprogress = (ev) => {
                    if (!ev.lengthComputable) return;
                    const pct = Math.round((ev.loaded / ev.total) * 100);
                    if (hooks && typeof hooks.onProgress === 'function') {
                        hooks.onProgress(pct);
                    }
                    // Also dispatch the same public event as the WS path
                    // so app code doesn't care which transport we used.
                    window.dispatchEvent(new CustomEvent('djust:upload:progress', {
                        detail: { ref: spec.key, progress: pct, status: 'uploading', mode: 'presigned' }
                    }));
                };
            }

            xhr.onload = () => {
                if (xhr.status >= 200 && xhr.status < 300) {
                    const result = { key: spec.key, status: xhr.status };
                    if (hooks && typeof hooks.onComplete === 'function') {
                        hooks.onComplete(result);
                    }
                    window.dispatchEvent(new CustomEvent('djust:upload:progress', {
                        detail: { ref: spec.key, progress: 100, status: 'complete', mode: 'presigned' }
                    }));
                    resolve(result);
                } else {
                    const err = new Error('Presigned PUT failed: HTTP ' + xhr.status);
                    if (hooks && typeof hooks.onError === 'function') hooks.onError(err);
                    window.dispatchEvent(new CustomEvent('djust:upload:error', {
                        detail: { file: file.name, error: err.message, mode: 'presigned' }
                    }));
                    reject(err);
                }
            };

            xhr.onerror = () => {
                const err = new Error('Presigned PUT network failure');
                if (hooks && typeof hooks.onError === 'function') hooks.onError(err);
                window.dispatchEvent(new CustomEvent('djust:upload:error', {
                    detail: { file: file.name, error: err.message, mode: 'presigned' }
                }));
                reject(err);
            };

            xhr.send(file);
        });
    }

    /**
     * Cancel an active upload.
     */
    function cancelUpload(ws: any, ref: any) {
        const upload = activeUploads.get(ref);
        if (upload) {
            const cancelFrame = buildFrame(FRAME_CANCEL, upload.refBytes);
            ws.ws.send(cancelFrame);
            activeUploads.delete(ref);
            if (upload.reject) {
                upload.reject(new Error('Upload cancelled'));
            }
        }
    }

    // ========================================================================
    // Progress UI (#3289)
    // ========================================================================
    //
    // The upload ref is minted client-side when a file is picked, so a server
    // template can't render `data-upload-ref` ahead of time. Instead the
    // client attaches the ref to each `[dj-upload-progress="<slot>"]`
    // container when the upload starts:
    //   - bind mode: the container already holds a progress bar (a
    //     `[role=progressbar]`, `.upload-progress-bar` or <progress>, e.g.
    //     rendered by {% theme_progress %}); the container itself becomes the
    //     ref host and that bar is driven by the upload. One bar per slot, so
    //     files uploaded one after another reuse it.
    //   - render mode: the container is empty, so a per-file item (name,
    //     <progress>, percent text) is appended. Items carry
    //     `data-upload-generated` and are cleared at the next file selection.

    const PROGRESS_BAR_SELECTOR = '.upload-progress-bar, [role="progressbar"], progress';
    const INDETERMINATE_SUFFIX = 'progress-indeterminate';

    // Slot names and refs reach a selector from the DOM / the wire; escape them
    // so a quote or backslash can't break (or widen) the attribute selector.
    function cssEscape(value: any) {
        const str = String(value);
        if (typeof CSS !== 'undefined' && CSS && typeof CSS.escape === 'function') {
            return CSS.escape(str);
        }
        return str.replace(/["\\]/g, '\\$&');
    }

    function hasProgressBar(container: HTMLElement) {
        // A bare <progress dj-upload-progress> (or a bar element carrying the
        // directive itself) is the bar.
        if (container.matches(PROGRESS_BAR_SELECTOR)) return true;
        const bars = container.querySelectorAll(PROGRESS_BAR_SELECTOR);
        for (const bar of bars) {
            if (!bar.closest('[data-upload-generated]')) return true;
        }
        return false;
    }

    function progressBars(host: HTMLElement) {
        const bars = Array.from(host.querySelectorAll(PROGRESS_BAR_SELECTOR));
        if (host.matches(PROGRESS_BAR_SELECTOR)) bars.unshift(host);
        return bars;
    }

    /**
     * A themed indeterminate track has no fill and animates via a
     * `*progress-indeterminate` class. Once a real percentage arrives, drop the
     * class and add the fill (`<prefix>progress-bar`) the determinate markup has.
     */
    function leaveIndeterminate(track: any) {
        const cls: any = Array.from(track.classList).find((c: any) => c.endsWith(INDETERMINATE_SUFFIX));
        if (!cls) return;
        track.classList.remove(cls);
        if (!track.firstElementChild) {
            const fill = document.createElement('div');
            fill.className = cls.slice(0, -INDETERMINATE_SUFFIX.length) + 'progress-bar';
            track.appendChild(fill);
        }
    }

    function setProgressValue(host: HTMLElement, progress: any, initial?: boolean) {
        progressBars(host).forEach(el => {
            if (el.tagName === 'PROGRESS') {
                (el as FormField).value = progress;
                return;
            }
            const isTrack = el.getAttribute('role') === 'progressbar';
            const isBar = el.classList.contains('upload-progress-bar');
            if (isTrack && !isBar) {
                const indeterminate = Array.from(el.classList)
                    .some(c => c.endsWith(INDETERMINATE_SUFFIX));
                // The initial 0% is not a measurement: keep an indeterminate
                // bar indeterminate until the first real percentage.
                if (indeterminate && initial) return;
                leaveIndeterminate(el);
            }
            if (isBar) {
                el.style.width = progress + '%';
            } else if (isTrack && el.firstElementChild
                       && !el.querySelector('.upload-progress-bar')) {
                // Themed markup: the track carries role=progressbar, its
                // first child is the fill.
                (el.firstElementChild as HTMLElement).style.width = progress + '%';
            }
            if (isTrack || isBar) {
                el.setAttribute('aria-valuenow', progress);
            }
        });
        host.querySelectorAll('.upload-progress-text').forEach((el: HTMLElement) => {
            el.textContent = progress + '%';
        });
    }

    /**
     * Idempotently give every `[dj-upload-progress="<uploadName>"]` container a
     * host for `ref`. Safe to call again mid-upload: a DOM morph can strip the
     * `data-upload-ref` marker (or the generated item), so progress messages
     * re-attach before updating.
     */
    function attachProgressUI(uploadName: string, ref: any, file: File) {
        const containers = document.querySelectorAll(
            `[dj-upload-progress="${cssEscape(uploadName)}"]`);
        const refSel = `[data-upload-ref="${cssEscape(ref)}"]`;
        containers.forEach(container => {
            if (container.getAttribute('data-upload-ref') === ref
                || container.querySelector(refSel)) {
                return;
            }
            if (hasProgressBar(container)) {
                container.setAttribute('data-upload-ref', ref);
                setProgressValue(container, 0, true);
                return;
            }
            const item = document.createElement('div');
            item.className = 'upload-progress-item';
            item.setAttribute('data-upload-ref', ref);
            item.setAttribute('data-upload-generated', '');

            const name = document.createElement('span');
            name.className = 'upload-progress-name';
            name.textContent = file && file.name ? file.name : '';
            item.appendChild(name);

            const bar = document.createElement('progress');
            bar.className = 'upload-progress-bar';
            bar.max = 100;
            bar.value = 0;
            if (file && file.name) bar.setAttribute('aria-label', file.name);
            item.appendChild(bar);

            const text = document.createElement('span');
            text.className = 'upload-progress-text';
            text.textContent = '0%';
            item.appendChild(text);

            container.appendChild(item);
        });
    }

    /** Drop the per-file items rendered for a previous selection. */
    function clearProgressUI(uploadName: string) {
        document.querySelectorAll(
            `[dj-upload-progress="${cssEscape(uploadName)}"] [data-upload-generated]`)
            .forEach(item => item.remove());
    }

    const NOT_SENT = 'Not sent: there is no connection.';
    // How long the files left of a selection wait for a lost connection.
    const RECONNECT_WAIT_MS = 30000;

    /** Tell the page that `file` was not uploaded. */
    function reportUploadError(file: File, error: any, detail?: Params) {
        window.dispatchEvent(new CustomEvent('djust:upload:error', {
            detail: { file: file.name, error, ...detail }
        }));
    }

    /**
     * The socket of `ws` is gone, and what the server had of its uploads with
     * it: end each one, so its caller is told and the next file can go. A page
     * that is being left (`leaving`) cancels them instead.
     */
    function connectionLost(ws: any, leaving: boolean) {
        for (const [ref, upload] of Array.from(activeUploads)) {
            if (upload.ws !== ws) continue;
            // The resume record outlives the connection.
            upload.fileHint = null;
            const error = leaving ? 'Upload cancelled' : 'The connection was lost during the upload.';
            handleUploadProgress({ ref, progress: 0, status: leaving ? 'cancelled' : 'error', error });
            if (!leaving) reportUploadError(upload.file, error, { uploadName: upload.uploadName, ref });
        }
    }

    /** Resolves to whether `ws` can carry an upload, waiting while it reconnects. */
    async function uploadsReady(ws: any) {
        const deadline = Date.now() + RECONNECT_WAIT_MS;
        while (liveViewWS === ws && ws && ws.enabled && ws.transportName !== 'sse') {
            if (isWSConnected() && ws.viewMounted) return true;
            if (Date.now() >= deadline) break;
            await new Promise(resolve => setTimeout(resolve, 100));
        }
        return false;
    }

    /** Upload the files picked, dropped or pasted on `element`, one after another. */
    async function uploadFiles(files: any, uploadName: string, config: Params, element: HTMLElement) {
        const ws = liveViewWS;
        for (const file of files) {
            // Validate client-side
            if (config && file.size > config.max_file_size) {
                console.warn('[Upload] File too large: %s (%d > %d)', String(file.name), file.size, config.max_file_size);
                reportUploadError(file, 'File too large');
                continue;
            }
            if (!(await uploadsReady(ws))) {
                // The page was left: nobody is waiting for these files.
                if (!element.isConnected) return;
                console.error('[Upload] WebSocket not connected');
                reportUploadError(file, NOT_SENT, { uploadName });
                continue;
            }
            try {
                const result = await uploadFile(ws, uploadName, file, config, { targetId: slotIdFor(element) });
                if (globalThis.djustDebug) console.log('[Upload] Complete: %s %o', String(file.name), result);
            } catch (err) {
                console.error('[Upload] Failed: %s %o', String(file.name), err);
            }
        }
    }

    /**
     * Handle upload progress message from server.
     */
    function handleUploadProgress(data: ServerFrame) {
        const { ref, progress, status } = data;
        // The server's reason for an error or a cancel (#4118): an
        // UploadError refusal's message, a timeout, a cancel by the view.
        const reason = typeof data.error === 'string' && data.error ? data.error : null;
        const upload = activeUploads.get(ref);

        if (upload) attachProgressUI(upload.uploadName, ref, upload.file);

        // Update progress bars and text in DOM
        document.querySelectorAll(`[data-upload-ref="${cssEscape(ref)}"]`).forEach(host => {
            setProgressValue(host, progress);
            host.setAttribute('data-upload-status', status);
        });

        // Dispatch custom event for app-level handling
        window.dispatchEvent(new CustomEvent('djust:upload:progress', {
            detail: { ref, progress, status, error: reason, uploadName: upload ? upload.uploadName : null }
        }));

        if (status === 'complete') {
            if (upload && upload.resolve) {
                upload.resolve({ ref, status: 'complete' });
            }
            if (upload && upload.fileHint) {
                // Clear the IndexedDB resumable record — upload is done.
                deleteResumableRecord(upload.fileHint);
            }
            activeUploads.delete(ref);
        } else if (status === 'error' || status === 'cancelled') {
            if (upload && upload.reject) {
                const fallback = status === 'error' ? 'Upload failed on server' : 'Upload cancelled';
                upload.reject(new Error(reason || fallback));
            }
            if (upload && upload.fileHint) {
                deleteResumableRecord(upload.fileHint);
            }
            activeUploads.delete(ref);
        }
    }

    /**
     * Generate image preview for a file.
     * @returns {Promise<string>} Data URL
     */
    function generatePreview(file: File): Promise<string> {
        return new Promise((resolve, reject) => {
            if (!file.type.startsWith('image/')) {
                reject(new Error('Not an image'));
                return;
            }
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result as string);
            reader.onerror = () => reject(reader.error);
            reader.readAsDataURL(file);
        });
    }

    /**
     * Show previews in a dj-upload-preview container.
     */
    async function showPreviews(uploadName: string, files: any) {
        const containers = document.querySelectorAll(`[dj-upload-preview="${cssEscape(uploadName)}"]`);
        if (containers.length === 0) return;

        for (const container of containers) {
            container.innerHTML = '';

            for (const file of files) {
                const wrapper = document.createElement('div');
                wrapper.className = 'upload-preview-item';

                if (file.type.startsWith('image/')) {
                    try {
                        const dataUrl = await generatePreview(file);
                        const img = document.createElement('img');
                        img.src = dataUrl;
                        img.alt = file.name;
                        img.className = 'upload-preview-image';
                        wrapper.appendChild(img);
                    } catch (_e) {
                        // Fall through to filename display
                    }
                }

                const info = document.createElement('span');
                info.className = 'upload-preview-name';
                info.textContent = file.name;
                wrapper.appendChild(info);

                const size = document.createElement('span');
                size.className = 'upload-preview-size';
                size.textContent = formatSize(file.size);
                wrapper.appendChild(size);

                container.appendChild(wrapper);
            }
        }
    }

    function formatSize(bytes: number) {
        if (bytes < 1024) return bytes + ' B';
        if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
        return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
    }

    /**
     * Handle file selection from dj-upload input.
     */
    async function handleFileSelect(input: FormField, uploadName: string) {
        const files = Array.from(input.files!);
        if (files.length === 0) return;

        // eslint-disable-next-line security/detect-object-injection
        const config = uploadConfigs[uploadName!];

        // Show previews
        clearProgressUI(uploadName);
        await showPreviews(uploadName, files);

        // Auto-upload if configured (default)
        if (!config || config.auto_upload !== false) {
            await uploadFiles(files, uploadName, config, input);
        }
    }

    /**
     * Bind upload-related event handlers.
     * Called after DOM updates (mount, patch, etc.)
     */
    // `changes` (#4001): a patch's change record; then only the elements it
    // inserted or re-attributed are visited (window.djust._scanSet).
    function bindUploadHandlers(_scope: Root, changes: ChangeSet) {
        const scan = (sel: string) => (changes && window.djust._scanSet
            ? window.djust._scanSet(sel, changes) : document.querySelectorAll(sel));
        // File inputs with dj-upload
        scan('[dj-upload]').forEach((input: any) => {
            const uploadName = input.getAttribute('dj-upload');

            // #2858 — the change closure captures `uploadName` at bind time,
            // and an input that survives a morphdom patch keeps BOTH the
            // listener and the `_djUploadBound` marker, so the marker alone
            // cannot justify the skip (#2845/#2855 shape): skip only on an
            // unchanged slot name; evict the old listener and rebuild from
            // the current slot otherwise. Re-mark unconditionally.
            if (input._djUploadBound) {
                if (input._djUploadBoundKey === uploadName) return;
                if (input._djUploadChangeHandler) {
                    input.removeEventListener('change', input._djUploadChangeHandler);
                }
            }
            input._djUploadBound = true;
            input._djUploadBoundKey = uploadName;

            // Set accept attribute from config
            // eslint-disable-next-line security/detect-object-injection
            const config = uploadConfigs[uploadName!];
            if (config && config.accept && !input.getAttribute('accept')) {
                input.setAttribute('accept', config.accept);
            }
            if (config && config.max_entries > 1 && !input.hasAttribute('multiple')) {
                input.setAttribute('multiple', '');
            }

            const changeHandler = () => handleFileSelect(input, uploadName!);
            input._djUploadChangeHandler = changeHandler;
            input.addEventListener('change', changeHandler);
        });

        // Drop zones with dj-upload-drop
        scan('[dj-upload-drop]').forEach((zone: any) => {
            const uploadName = zone.getAttribute('dj-upload-drop');

            // #2858 — same rebuild-or-skip rule as the [dj-upload] loop
            // above. All THREE zone listeners capture `uploadName`, so a
            // changed slot name evicts all three and rebuilds them from the
            // current slot; an unchanged one must not re-attach (a second
            // drop listener would upload every dropped file twice).
            if (zone._djDropBound) {
                if (zone._djDropBoundKey === uploadName) return;
                const stale = zone._djDropHandlers || [];
                for (const entry of stale) {
                    zone.removeEventListener(entry[0], entry[1]);
                }
            }
            zone._djDropBound = true;
            zone._djDropBoundKey = uploadName;

            const handlers: any[] = [];
            const on = (eventType: string, handler: (...args: any[]) => any) => {
                zone.addEventListener(eventType, handler);
                handlers.push([eventType, handler]);
            };

            on('dragover', (e: Event) => {
                e.preventDefault();
                e.stopPropagation();
                zone.classList.add('upload-dragover');
            });

            on('dragleave', (e: Event) => {
                e.preventDefault();
                e.stopPropagation();
                zone.classList.remove('upload-dragover');
            });

            on('drop', async (e: DragEvent) => {
                e.preventDefault();
                e.stopPropagation();
                zone.classList.remove('upload-dragover');

                const files = Array.from(e.dataTransfer!.files);
                if (files.length === 0) return;

                // eslint-disable-next-line security/detect-object-injection
                const config = uploadConfigs[uploadName!];
                clearProgressUI(uploadName!);
                await showPreviews(uploadName!, files);

                await uploadFiles(files, uploadName!, config, zone);
            });
            zone._djDropHandlers = handlers;
        });
    }

    // ========================================================================
    // Exports
    // ========================================================================

    /**
     * Route a FileList obtained from `ClipboardEvent.clipboardData.files`
     * (the `dj-paste` flow) through the same upload pipeline used by
     * file-input and drag-drop uploads. Expects the target element to
     * have a `dj-upload="<slot_name>"` attribute whose slot has been
     * configured via `setUploadConfigs`.
     *
     * Returns a promise that resolves once every pasted file has been
     * uploaded (or rejected client-side). Errors for individual files
     * are dispatched as `djust:upload:error` events; they do not throw.
     */
    async function queueClipboardFiles(element: HTMLElement, fileList: FileList | File[]) {
        if (!fileList || fileList.length === 0) return;
        const uploadName = element && element.getAttribute && element.getAttribute('dj-upload');
        if (!uploadName) return;

        // eslint-disable-next-line security/detect-object-injection
        const config = uploadConfigs[uploadName!];
        const files = Array.from(fileList);

        clearProgressUI(uploadName);
        await showPreviews(uploadName, files);

        await uploadFiles(files, uploadName, config, element);
    }

    // An upload_progress decided inside a turn (the view's cancel_upload(),
    // #4118) arrives as a push event at the turn's end.
    window.addEventListener('djust:push_event', (event) => {
        const detail = (event as CustomEvent).detail || {};
        if (detail.event === 'djust:upload_progress' && detail.payload && detail.payload.ref) {
            handleUploadProgress(detail.payload);
        }
    });

    window.djust.uploads = {
        setConfigs: setUploadConfigs,
        handleProgress: handleUploadProgress,
        connectionLost: connectionLost,
        bindHandlers: bindUploadHandlers,
        cancelUpload: (ref: any) => cancelUpload(liveViewWS, ref),
        activeUploads: activeUploads,
        queueClipboardFiles: queueClipboardFiles,
        // v0.5.7 (#820) — pre-signed S3 PUT: client-direct upload to
        // object storage. Server returns { mode: 'presigned', url, key,
        // fields }; app code calls uploadPresigned(spec, file, hooks).
        uploadPresigned: uploadFilePresigned,
        // v0.5.7 (#821) — resumable uploads across WS disconnects.
        handleResumed: handleUploadResumed,
        openResumableDb,
        saveResumableRecord,
        loadResumableRecord,
        deleteResumableRecord,
        listResumableRecords,
        fileHintKey,
        uuidStringToBytes,
        uploadFile: (file: File, uploadName: string, opts: Params) => {
            // eslint-disable-next-line security/detect-object-injection
            const cfg = uploadConfigs[uploadName!];
            return uploadFile(liveViewWS, uploadName, file, cfg, opts || {});
        },
    };

})();
