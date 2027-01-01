import { _warnDeadScripts } from './03-websocket.ts';
import { reinitAfterDOMUpdate } from './09-event-binding.ts';
import { teardownPollsIn } from './12-vdom-patch.ts';


// ============================================================================
// Streaming — Real-time partial DOM updates (LLM chat, live feeds, etc.)
// ============================================================================

/**
 * Handle a "stream" WebSocket message by applying DOM operations directly.
 *
 * Message format:
 *   { type: "stream", stream: "messages", ops: [
 *       { op: "replace", target: "#message-list", html: "..." },
 *       { op: "append",  target: "#message-list", html: "<div>...</div>" },
 *       { op: "prepend", target: "#message-list", html: "<div>...</div>" },
 *       { op: "delete",  target: "#msg-42" },
 *       { op: "text",    target: "#output",       text: "partial token" },
 *       { op: "error",   target: "#output",       error: "Something failed" },
 *   ]}
 *
 * DOM attributes:
 *   dj-stream="stream_name"           — marks an element as a stream target
 *   dj-stream-mode="append|replace|prepend" — default insertion mode for text ops
 */

// Track active streams for error recovery and state
const _activeStreams = new Map();

/**
 * Route an insert into a [dj-virtual] container's item pool (#2017 item 1).
 *
 * A virtual container's children are only the visible WINDOW; the full
 * collection lives in the list's item pool with off-window rows detached.
 * Appending straight into the shell therefore does not add a row to the list
 * at all — it is not counted for the spacer height, not reachable by
 * scrolling, and dropped on the next re-render.
 *
 * Runtime lookup: 29-virtual-list.ts loads after this module.
 *
 * @returns {boolean} true if handled (caller must then skip its direct DOM path)
 */
function _virtualSplice(el: HTMLElement, frag: DocumentFragment | HTMLElement, at: number): boolean {
    if (!globalThis.djust || typeof globalThis.djust._virtualInsert !== 'function') return false;
    const nodes = Array.prototype.filter.call(frag.childNodes, (n) => n.nodeType === 1);
    if (nodes.length === 0) return false;
    return globalThis.djust._virtualInsert(el, nodes, at);
}

/** Prune a [dj-virtual] container's pool rather than its visible window. */
function _virtualPruneOp(el: HTMLElement, limit: number, edge: string) {
    if (!globalThis.djust || typeof globalThis.djust._virtualPrune !== 'function') return false;
    return globalThis.djust._virtualPrune(el, limit, edge);
}

export function handleStreamMessage(data: ServerFrame) {
    const ops = data.ops;
    if (!ops || !Array.isArray(ops)) return;

    const streamName = data.stream || '__default__';

    // Track stream as active
    if (!_activeStreams.has(streamName)) {
        _activeStreams.set(streamName, { started: Date.now(), errorCount: 0 });
    }

    for (const op of ops) {
        try {
            _applyStreamOp(op, streamName);
        } catch (err) {
            console.error('[LiveView:stream] Error applying op:', op, err);
            const info = _activeStreams.get(streamName);
            if (info) info.errorCount++;
        }
    }

    // Re-bind events and hooks on new DOM content
    reinitAfterDOMUpdate();
}

/**
 * Apply a single stream operation to the DOM.
 */
function _applyStreamOp(op: any, streamName: string) {
    const target = op.target;
    if (!target) return;

    // Resolve target element(s)
    const el = document.querySelector(target);
    if (!el) {
        if (globalThis.djustDebug) {
            console.warn('[LiveView:stream] Target not found:', target);
        }
        return;
    }

    switch (op.op) {
        case 'replace':
            // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
            teardownPollsIn(el, true);
            el.innerHTML = op.html || '';
            // #2058: streaming HTML ops (LLM chat / live feeds) go through
            // innerHTML — a classic <script> in the streamed HTML is
            // silently dead exactly like #1848. Loud DEBUG-mode warning.
            _warnDeadScripts(el);
            _removeStreamError(el);
            _dispatchStreamEvent(el, 'stream:update', { op: 'replace', stream: streamName });
            break;

        case 'append': {
            const frag = _htmlToFragment(op.html);
            // #2058: scan BEFORE appendChild empties the fragment.
            _warnDeadScripts(frag);
            // A [dj-virtual] container's children are only the visible
            // WINDOW — appending into it does not add a row to the list
            // (#2017 item 1). Route into the item pool instead.
            if (!_virtualSplice(el, frag, -1)) {
                el.appendChild(frag);
            }
            _autoScroll(el);
            _removeStreamError(el);
            _dispatchStreamEvent(el, 'stream:update', { op: 'append', stream: streamName });
            break;
        }

        case 'prepend': {
            const frag = _htmlToFragment(op.html);
            // #2058: scan BEFORE insertBefore empties the fragment.
            _warnDeadScripts(frag);
            if (!_virtualSplice(el, frag, 0)) {
                el.insertBefore(frag, el.firstChild);
            }
            _removeStreamError(el);
            _dispatchStreamEvent(el, 'stream:update', { op: 'prepend', stream: streamName });
            break;
        }

        case 'delete':
            _dispatchStreamEvent(el, 'stream:remove', { stream: streamName });
            teardownPollsIn(el);
            el.remove();
            break;

        case 'prune': {
            // Stream `:limit` garbage-collection. Trim children from the
            // specified edge ('top' removes from the start, 'bottom' from
            // the end) until `limit` or fewer element children remain.
            const limit = typeof op.limit === 'number' ? Math.max(0, op.limit) : 0;
            const edge = op.edge === 'bottom' ? 'bottom' : 'top';
            // On a [dj-virtual] container `.children` is only the visible
            // window, so trimming it would prune the wrong rows and leave
            // the pool untouched (#2017 item 1).
            if (!_virtualPruneOp(el, limit, edge)) {
                // `.children` is an HTMLCollection — always element-only, no
                // nodeType filter needed (was redundant per review #801).
                const kids = Array.from(el.children);
                while (kids.length > limit) {
                    const victim: any = edge === 'top' ? kids.shift() : kids.pop();
                    if (!victim) break;
                    teardownPollsIn(victim);
                    victim.remove();
                }
            }
            _dispatchStreamEvent(el, 'stream:prune', { stream: streamName, edge, limit });
            break;
        }

        case 'text': {
            // Streaming text content — respects dj-stream-mode attribute
            const text = op.text || '';
            const mode = op.mode || el.getAttribute('dj-stream-mode') || 'append';
            _applyTextOp(el, text, mode);
            _autoScroll(el);
            _removeStreamError(el);
            _dispatchStreamEvent(el, 'stream:text', { text, mode, stream: streamName });
            break;
        }

        case 'error': {
            // Show error state while preserving partial content
            const errorMsg = op.error || 'Stream error';
            _showStreamError(el, errorMsg);
            _dispatchStreamEvent(el, 'stream:error', { error: errorMsg, stream: streamName });
            break;
        }

        case 'done': {
            // Stream completed
            _activeStreams.delete(streamName);
            el.removeAttribute('data-stream-active');
            _dispatchStreamEvent(el, 'stream:done', { stream: streamName });
            break;
        }

        case 'start': {
            // Stream started — set active state
            el.setAttribute('data-stream-active', 'true');
            _removeStreamError(el);
            _dispatchStreamEvent(el, 'stream:start', { stream: streamName });
            break;
        }

        default:
            console.warn('[LiveView:stream] Unknown op:', op.op);
    }
}

/**
 * Apply text content with append/replace/prepend modes.
 */
function _applyTextOp(el: HTMLElement, text: string, mode: string) {
    switch (mode) {
        case 'replace':
            el.textContent = text;
            break;
        case 'prepend':
            el.textContent = text + el.textContent;
            break;
        case 'append':
        default:
            el.textContent += text;
            break;
    }
    el.setAttribute('data-stream-active', 'true');
}

/**
 * Show an error indicator on a stream target, preserving existing content.
 */
function _showStreamError(el: HTMLElement, message: string) {
    el.setAttribute('data-stream-error', 'true');
    el.removeAttribute('data-stream-active');

    // Add error element if not already present
    let errorEl = el.querySelector('.dj-stream-error');
    if (!errorEl) {
        errorEl = document.createElement('div');
        errorEl.className = 'dj-stream-error';
        errorEl.setAttribute('role', 'alert');
        el.appendChild(errorEl);
    }
    errorEl.textContent = message;
}

/**
 * Remove error state from a stream target.
 */
function _removeStreamError(el: HTMLElement) {
    el.removeAttribute('data-stream-error');
    const errorEl = el.querySelector('.dj-stream-error');
    if (errorEl) errorEl.remove();
}

/**
 * Dispatch a custom event on a stream target element.
 */
function _dispatchStreamEvent(el: HTMLElement, eventName: string, detail: Params) {
    el.dispatchEvent(new CustomEvent(eventName, {
        bubbles: true,
        detail: detail,
    }));
}

/**
 * Parse an HTML string into a DocumentFragment.
 */
function _htmlToFragment(html: string) {
    const template = document.createElement('template');
    // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
    template.innerHTML = html || '';
    return template.content;
}

/**
 * Auto-scroll a container to the bottom if the user is near the bottom.
 * "Near" = within 100px of the bottom before the update.
 */
function _autoScroll(el: HTMLElement) {
    const threshold = 100;
    const isNearBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) < threshold;
    if (isNearBottom) {
        requestAnimationFrame(() => {
            el.scrollTop = el.scrollHeight;
        });
    }
}

/**
 * Get info about active streams (for debugging).
 */
export function getActiveStreams() {
    const result: Params = {};
    for (const [name, info] of _activeStreams) {
        // eslint-disable-next-line security/detect-object-injection
        result[name] = { ...info };
    }
    return result;
}

// Expose for WebSocket handler
window.djust = window.djust || {};
window.djust.handleStreamMessage = handleStreamMessage;
window.djust.getActiveStreams = getActiveStreams;
