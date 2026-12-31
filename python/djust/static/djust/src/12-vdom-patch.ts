import { UNSAFE_KEYS } from './00b-core-constants.ts';
import { _warnDeadScripts, findPageViewContainer } from './03-websocket.ts';
import { _activeSlot } from './04-cache.ts';
import { _cleanupScopedListeners, getLiveViewRoot } from './09-event-binding.ts';


// === VDOM Patch Application ===

// Present only during an explicit, authenticated cold-mount morph. This is
// server-issued location metadata, never a client event-routing authority.
let _ownedChildMount: any = null;

export function _withOwnedChildMount(bindings: Map<any, any> | null, callback: (...args: any[]) => any) {
    const previous = _ownedChildMount;
    _ownedChildMount = null;
    if (Array.isArray(bindings) && bindings.length <= 256 && bindings.every(
        (pair) => Array.isArray(pair) && pair.length === 2 && pair.every(
            (value) => typeof value === 'string' && value.length > 0 && value.length <= 128))) {
        const current = new Map(bindings);
        if (current.size === bindings.length) _ownedChildMount = current;
    }
    try { return callback(); }
    finally { _ownedChildMount = previous; }
}

function _reconcileIgnoredOwnedChildren(existing: HTMLElement, desired: HTMLElement) {
    if (_ownedChildMount === null) return;
    const belongs = (node: Node, host: HTMLElement) => {
        for (let parent = node.parentElement; parent && parent !== host; parent = parent.parentElement) {
            if (parent.hasAttribute('dj-view')) return false;
        }
        return true;
    };
    const selector = '[dj-view][data-djust-embedded]';
    const current = new Map();
    for (const child of desired.querySelectorAll(selector)) {
        const slot = child.getAttribute('data-djust-embedded');
        if (belongs(child, desired) && _ownedChildMount.get(slot) === child.getAttribute('dj-id')) {
            current.set(slot, child);
        }
    }
    // Old parent IDs inside ignored client DOM cannot address the new server
    // baseline. Child-view interiors have their own ID scope and are excluded.
    for (const node of existing.querySelectorAll('[dj-id]')) {
        if (belongs(node, existing) && !node.hasAttribute('dj-view')) node.removeAttribute('dj-id');
    }
    const rootId = desired.getAttribute('dj-id');
    if (rootId) existing.setAttribute('dj-id', rootId);
    else existing.removeAttribute('dj-id');
    for (const child of existing.querySelectorAll(selector)) {
        if (!belongs(child, existing)) continue;
        const replacement = current.get(child.getAttribute('data-djust-embedded'));
        teardownPollsIn(child);
        _cleanupScopedListeners(child);
        if (replacement) child.replaceWith(replacement.cloneNode(true));
        else child.remove();
    }
}

/**
 * Sanitize a djust ID for safe logging (defense-in-depth).
 * @param {*} id - The ID to sanitize
 * @returns {string} - Sanitized ID safe for logging
 */
function sanitizeIdForLog(id: any): string {
    if (!id) return 'none';
    return String(id).slice(0, 20).replace(/[^\w-]/g, '');
}

/**
 * Like sanitizeIdForLog but keeps dots, for values that are dotted NAMES
 * (e.g. a dj-virtual context variable "chat.rows"). Stripping the dot would
 * mangle the identifier the message exists to report.
 */
function sanitizeNameForLog(name: string) {
    if (!name) return 'none';
    return String(name).slice(0, 40).replace(/[^\w.-]/g, '');
}

// Throttle for the dj-virtual miss diagnosis (#2017): the lookup is O(items)
// and the miss path can fire once per patch in a batch.
const VIRTUAL_DIAGNOSIS_THROTTLE_MS = 1000;
let _lastVirtualDiagnosisAt = -Infinity;

/**
 * Returns true if a comment node's text content matches the dj-if family
 * preserved by the server's VDOM parser. Mirrors
 * `crates/djust_vdom/src/parser.rs:494-499` so client-side path-fallback
 * traversal counts the same comments the server emits.
 *
 * Accepts:
 *   - exact `dj-if` (legacy single-comment placeholder for false-no-else
 *     pure-text conditionals — issue #295)
 *   - `dj-if<space-or-tab>...` (boundary-marker opening, e.g.
 *     `dj-if id="if-0"` or `dj-if id="if-a3b1c2d4-0"` after the Stage 11
 *     prefix fix on PR #1363)
 *   - `/dj-if` (boundary-marker closing)
 *
 * Rejects lookalikes like `dj-iffy`, `dj-if-extra`, `dj-ifid="x"`, etc.
 *
 * @param {string} text - The comment's textContent (may contain leading/
 *   trailing whitespace; trim() is applied internally to match the
 *   server's `.trim()`).
 * @returns {boolean}
 */
export function isDjIfComment(text: string): boolean {
    if (typeof text !== 'string') return false;
    const trimmed = text.trim();
    if (trimmed === 'dj-if') return true;
    if (trimmed === '/dj-if') return true;
    // Boundary-open marker: `dj-if<space-or-tab>...`. Crucially must
    // NOT match `dj-iffy`, `dj-if-extra`, `dj-ifid=...` — only a literal
    // space or tab after `dj-if` qualifies, mirroring the server predicate.
    return trimmed.startsWith('dj-if ') || trimmed.startsWith('dj-if\t');
}

/**
 * #3302: a view whose root is `<body>` (`<body dj-view>` / `<body dj-root>`
 * with no root declared inside it).
 * Its VDOM children are the page's top-level siblings, but the live `<body>`
 * also holds nodes the server never rendered for this view: djust's own
 * injected scripts and debug panel, browser-extension and dev-toolbar nodes.
 * Those are "foreign": a body child element with no `dj-id` once the view has
 * been mounted (the server stamps every element it renders). Morphs, path
 * resolution and content replacement must leave them alone.
 */
export function pageRootIsBody() {
    const body = document.body;
    if (!body || !(body.hasAttribute('dj-view') || body.hasAttribute('dj-root'))) return false;
    // <body> is the root of LAST RESORT, as on the server: any root inside it
    // wins (a page that already works keeps its root). The containers of other
    // views (an embedded child, a lazy view before or after it hydrates) do not
    // count.
    for (const el of body.querySelectorAll('[dj-root], [dj-view]')) {
        if (el.closest('[data-djust-embedded], [dj-view][dj-lazy], [dj-view][data-djust-target]')) continue;
        return false;
    }
    return true;
}

export function isForeignBodyChild(node: HTMLElement) {
    return !!node && node.nodeType === Node.ELEMENT_NODE &&
        node.parentNode === document.body &&
        !node.hasAttribute('dj-id') &&
        bodyHasStampedChildren() &&
        pageRootIsBody();
}

/**
 * Have the server's elements under `<body>` been stamped with their dj-id (a
 * WebSocket/SSE mount or a content replacement did it)? Before that, and for
 * the whole life of an HTTP-only page (patches insert a few stamped nodes, the
 * rest never are), "no dj-id" cannot tell a server-rendered element from a
 * foreign one (see `_morphChildrenInner`).
 */
function bodyHasStampedChildren() {
    return !!(window.djust && window.djust._bodyStamped === true);
}

/** Record that the server's elements under `<body>` now carry their dj-id. */
export function markBodyStamped() {
    if (window.djust) window.djust._bodyStamped = true;
}

// ============================================================================
// dj-poll teardown
// ============================================================================

// Every element that currently owns a poll interval. A removal path tears
// down by CONTAINMENT against this set rather than by `[dj-poll]` query, so a
// poll whose element lost its attribute is still found. Kept in this module
// (not 09-event-binding.ts, which binds polls) because every removal path
// lives here, and some tests evaluate this file on its own.
export const _pollElements = new Set();

/**
 * Stop one element's poll: clear its interval and visibilitychange handler
 * and forget its bound key. The bind pass skips an element only when its
 * stored key matches, so one that comes back (a sticky subtree re-attached
 * after navigation, say) is re-bound.
 * @param {Element} element
 */
export function _teardownPoll(element: HTMLElement) {
    if (element._djustPollIntervalId) clearInterval(element._djustPollIntervalId);
    if (element._djustPollVisibilityHandler) {
        document.removeEventListener('visibilitychange', element._djustPollVisibilityHandler);
    }
    element._djustPollIntervalId = null;
    element._djustPollVisibilityHandler = null;
    element._djustPollBoundKey = null;
    _pollElements.delete(element);
}

/**
 * Stop the poll of `root` AND of every poll element inside it. Every path
 * that removes or replaces DOM calls this on what it removes: clearing only
 * the replaced node left a nested poll's interval running on the detached
 * element after a live_redirect mount, firing a handler the next view does
 * not have.
 * @param {Node} root - an element, fragment, or document
 * @param {boolean} [childrenOnly=false] - keep `root`'s own poll: for a
 *   container whose CONTENT is replaced while the container survives.
 */
export function teardownPollsIn(root: Node, childrenOnly?: boolean) {
    if (!root || _pollElements.size === 0) return;
    for (const element of Array.from(_pollElements)) {
        if (element === root) {
            if (!childrenOnly) _teardownPoll(element as HTMLElement);
        } else if (typeof root.contains === 'function' && root.contains(element as Node | null)) {
            _teardownPoll(element as HTMLElement);
        }
    }
}

/**
 * Give the page root the destination view's own `dj-poll` attributes.
 *
 * A mount replaces only the root's content, so after a live_redirect the root
 * element still carries the departing view's attributes, and a root poll
 * would keep calling a handler the new view does not have. The mount frame
 * names the root's poll attributes (`root_poll`, `{}` for none); a frame
 * without it (an older server) leaves the root alone. The next bind pass
 * stops a dropped poll and rebuilds a changed one; an unchanged one keeps its
 * phase (#2858).
 */
export function applyRootPoll(container: HTMLElement, rootPoll: any) {
    if (!container || !rootPoll || typeof rootPoll !== 'object') return;
    for (const name of ['dj-poll', 'dj-poll-interval']) {
        // eslint-disable-next-line security/detect-object-injection
        const value = rootPoll[name];
        if (typeof value === 'string') {
            if (container.getAttribute(name) !== value) container.setAttribute(name, value);
        } else if (container.hasAttribute(name)) {
            container.removeAttribute(name);
        }
    }
    if (!container.getAttribute('dj-poll')) teardownPollsIn(container, false);
}

/** Stop the polls whose element left the document or dropped `dj-poll`. */
export function _sweepOrphanedPolls() {
    for (const element of (Array.from(_pollElements) as Iterable<any>)) {
        if (!element.isConnected || !element.getAttribute('dj-poll')) _teardownPoll(element as HTMLElement);
    }
}

/**
 * Replace a container's content with server HTML (`innerHTML` semantics: the
 * inserted scripts stay inert). For `<body>` the foreign children survive, in
 * place, and the server's nodes land before any trailing foreign ones.
 */
export function replaceContainerHtml(container: HTMLElement, html: string) {
    if (container !== document.body || !pageRootIsBody()) {
        teardownPollsIn(container, true);
        container.innerHTML = html;
        return;
    }
    const all = Array.from(container.childNodes);
    const owned = all.filter((n) => !isForeignBodyChild(n as HTMLElement));
    const lastOwned = owned.length ? all.indexOf(owned[owned.length - 1]) : -1;
    const anchor = all.slice(lastOwned + 1).find((n) => isForeignBodyChild(n as HTMLElement)) || null;
    owned.forEach((n) => { teardownPollsIn(n); container.removeChild(n); });
    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    container.insertBefore(tpl.content, anchor);
    if (/\sdj-id=/.test(html)) markBodyStamped();
}

/**
 * Single source of truth for "does this child node count toward VDOM child
 * indices" (#1655). Both the path walker (``getNodeByPath``) and the index
 * resolver (``getSignificantChildren``) MUST agree, or index-based patches
 * (InsertChild/RemoveChild/MoveChild) land on the wrong node — the #1640 bug,
 * which existed because the two had independently-written copies of this rule
 * that drifted. Mirrors `crates/djust_vdom/src/parser.rs`:
 *   - elements always count;
 *   - text nodes count unless ASCII-whitespace-only (NBSP   is
 *     significant), except DIRECTLY inside a whitespace-preserving element
 *     (<pre>/<code>/<textarea>/<script>/<style>) where ALL text counts
 *     (preserveWhitespace=true; see isWhitespacePreserving, #3012);
 *   - a text node that is EXACTLY " " counts (#2999): the server keeps the
 *     whitespace between two inline siblings (`<b>A</b> <i>B</i>`) as exactly
 *     " " and drops all other whitespace-only runs. That decision depends on
 *     neighbours, so the server makes it once and encodes it in the node; the
 *     client must not re-derive it, because neighbours change mid-batch.
 *     Indentation ("\n    ") still does not count;
 *   - ONLY dj-if-family boundary comments count; the Rust parser drops every
 *     other HTML comment, so a plain <!-- comment --> must NOT shift indices.
 *
 * @param {Node} child
 * @param {boolean} [preserveWhitespace=false] — true when the parent is
 *   pre/code/textarea/script/style (isWhitespacePreserving).
 * @returns {boolean}
 */
export function isSignificantChild(child: Node, preserveWhitespace: boolean = false): boolean {
    // #3302: a <body> root's foreign children are not part of the VDOM.
    if (isForeignBodyChild(child as HTMLElement)) return false;
    if (child.nodeType === Node.ELEMENT_NODE) return true;
    if (child.nodeType === Node.TEXT_NODE) {
        if (preserveWhitespace) return true;
        const text = child.textContent;
        return text === ' ' || (/[^ \t\n\r\f]/.test(text!));
    }
    if (child.nodeType === Node.COMMENT_NODE) {
        return isDjIfComment(child.textContent!);
    }
    return false;
}

/**
 * Save the current focus state (active element, selection, scroll position).
 * Call before DOM mutations that may destroy focus. Pairs with restoreFocusState().
 *
 * @param {HTMLElement|null} [rootEl=null] — optional scoping root. When
 *   provided, the positional-fallback index is computed relative to this
 *   root (used by scoped sticky patch application so the focus index for
 *   a child view doesn't collide with the parent view's positional
 *   indices).
 * @returns {Object|null} Saved focus state, or null if no form element is focused.
 */
// Patch types that can put a new element on the page.
const _INSERTING_PATCH_TYPES = new Set(['InsertChild', 'InsertSubtree', 'Replace', 'VirtualInsert']);

function _patchCanInsert(patch: Patch) {
    return _INSERTING_PATCH_TYPES.has(patch.type);
}

/**
 * Focus the first [autofocus] element the batch inserted (#617, #3987).
 *
 * `prior` is the set of [autofocus] elements that were on the page before the
 * batch, or null when nothing should be focused: a form field the user is in
 * keeps focus, and a batch that inserts nothing has nothing new to focus.
 * An element that was already there is never focused again. The old guard
 * (`!focusState.id`, a field saveFocusState never sets) was always true, so
 * every patch focused the page's [autofocus] element: `blur` and `focusout`
 * fired on the field being typed in, and a clicked button lost focus to it.
 */
function _focusInsertedAutofocus(scope: Root, prior: any) {
    if (!prior) return;
    for (const el of scope.querySelectorAll('[autofocus]')) {
        if (!prior.has(el)) {
            if (document.activeElement !== el) el.focus();
            return;
        }
    }
}

function _focusNamesakes(scope: Root, name: string) {
    return scope.querySelectorAll(`[name="${CSS.escape(name)}"]`);
}

export function saveFocusState(rootEl = null) {
    const active = document.activeElement;
    if (!active || active === document.body || active === document.documentElement) {
        return null;
    }

    // Only save state for form elements and contenteditable
    const isFormEl = (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' || active.tagName === 'SELECT');
    const isEditable = (active as HTMLElement).isContentEditable;
    if (!isFormEl && !isEditable) {
        return null;
    }

    // Skip saving during broadcast updates — remote content should take effect.
    if (_isBroadcastUpdate) {
        return null;
    }

    // The element itself: a patch rarely replaces it, and then nothing has to be
    // looked up. The key below finds its replacement.
    const state: Params = { tag: active.tagName, el: active };

    // Build a matching key: prefer id, then name, then dj-id, then positional index
    if (active.id) {
        state.findBy = 'id';
        state.key = active.id;
    } else if ((active as FormField).name) {
        state.findBy = 'name';
        state.key = (active as FormField).name;
        // Rows of a formset and radios of a group share a name.
        const namesakes = Array.from(_focusNamesakes(rootEl || document, (active as FormField).name!));
        state.djId = active.getAttribute('dj-id');
        state.index = namesakes.indexOf(active as HTMLElement);
        state.count = namesakes.length;
    } else if (active.getAttribute && active.getAttribute('dj-id')) {
        state.findBy = 'dj-id';
        state.key = active.getAttribute('dj-id');
    } else {
        // Positional: index among same-tag siblings in the nearest dj-view.
        // Sticky patch applier passes rootEl so the index is scoped to the
        // sticky subtree, not the whole document.
        state.findBy = 'index';
        const root = rootEl || active.closest('[dj-view]') || document.body;
        const siblings = root.querySelectorAll(active.tagName.toLowerCase());
        state.key = Array.from(siblings).indexOf(active as HTMLElement);
    }

    // Save value and selection state
    if (active.tagName === 'TEXTAREA' || (active.tagName === 'INPUT' && !['checkbox', 'radio'].includes((active as FormField).type!))) {
        state.selStart = (active as FormField).selectionStart;
        state.selEnd = (active as FormField).selectionEnd;
        state.scrollTop = active.scrollTop;
        state.scrollLeft = active.scrollLeft;
    }

    return state;
}

/**
 * Restore focus state saved by saveFocusState().
 * Re-finds the element in the DOM (it may have been replaced) and restores
 * focus, selection range, and scroll position.
 *
 * @param {Object|null} state - Saved state from saveFocusState()
 * @param {HTMLElement|null} [rootEl=null] — optional scoping root. When
 *   provided, the lookup queries against ``rootEl`` instead of
 *   ``document``, so sticky/child patches don't resurrect a matching
 *   id-carrying element outside their own subtree.
 */
export function restoreFocusState(state: Params|null, rootEl: HTMLElement|null = null) {
    if (!state) return;

    const scope = rootEl || document;
    let el = null;
    if (state.el && state.el.isConnected) {
        el = state.el;
    } else if (state.findBy === 'id') {
        el = (rootEl && rootEl.querySelector)
            ? rootEl.querySelector('#' + CSS.escape(state.key))
            : document.getElementById(state.key);
    } else if (state.findBy === 'name') {
        const namesakes = Array.from(_focusNamesakes(scope, state.key));
        el = (state.djId && namesakes.find(field => field.getAttribute('dj-id') === state.djId)) || null;
        // By position only while there are as many as before: otherwise the
        // field was removed, or the position names another one.
        if (!el && (state.count === undefined || state.count === namesakes.length)) {
            el = namesakes[state.index || 0] || null;
        }
    } else if (state.findBy === 'dj-id') {
        el = scope.querySelector(`[dj-id="${CSS.escape(state.key)}"]`);
    } else {
        // Positional fallback — scoped to rootEl when provided.
        const root = rootEl || findPageViewContainer() || document.body; // #2632
        const candidates = root.querySelectorAll(state.tag.toLowerCase());
        el = candidates[state.key] || null;
    }

    if (!el) return;

    // Re-focus the element (won't re-trigger focus event if already focused)
    if (document.activeElement !== el) {
        el.focus({ preventScroll: true });
    }

    // Restore selection range for text inputs/textareas
    if (state.selStart !== undefined && typeof el.setSelectionRange === 'function') {
        try {
            el.setSelectionRange!(state.selStart, state.selEnd);
        } catch (_e) {
            // setSelectionRange throws on some input types (email, number)
        }
    }

    // Restore scroll position within the element
    if (state.scrollTop !== undefined) {
        el.scrollTop = state.scrollTop;
        el.scrollLeft = state.scrollLeft;
    }
}

/**
 * Resolve a DOM node using ID-based lookup (primary) or path traversal (fallback).
 *
 * Resolution strategy:
 * 1. If djustId is provided, try querySelector('[dj-id="..."]') - O(1), reliable
 * 2. Fall back to index-based path traversal
 *
 * @param {Array<number>} path - Index-based path (fallback)
 * @param {string|null} djustId - Compact djust ID for direct lookup (e.g., "1a")
 * @param {HTMLElement|null} [rootEl=null] — optional scoping root. When
 *   provided, both the dj-id lookup and the path traversal are scoped to
 *   ``rootEl``. Sticky LiveViews (Phase B) pass the sticky subtree here
 *   so a child's dj-id doesn't match the parent's.
 * @returns {Node|null} - Found node or null
 */
/**
 * The node that holds `node`'s children: a `<template>`'s parsed children are
 * in its `.content` fragment, which DOM child lists don't show; the server
 * VDOM counts them as the template's children (crates/djust_vdom parser).
 */
function childHost(node: HTMLElement): HTMLElement {
    return node && node.nodeType === 1 && node.tagName === 'TEMPLATE' && (node as HTMLTemplateElement).content
        ? ((node as HTMLTemplateElement).content as unknown as HTMLElement) : node;
}

/** `host`'s element child with dj-id `id`; `:scope` is not used on a fragment. */
function _childByDjId(node: HTMLElement, host: HTMLElement, id: string) {
    if (host === node) return node.querySelector(`:scope > [dj-id="${CSS.escape(id)}"]`);
    return Array.from(host.children).find((c) => c.getAttribute('dj-id') === id) || null;
}

// The containers of other views inside a view: their dj-ids are numbered by
// that view's own renders, so the same id can name an unrelated element there.
const _NESTED_VIEW_SELECTOR = '[dj-view], [data-djust-embedded], [dj-sticky-root]';

/**
 * The element with dj-id `id` that belongs to the view rooted at `scope`: the
 * first in document order with no other view's container between it and
 * `scope` (a `{% live_render %}` child or a sticky view numbers its ids
 * independently). Null when there is none.
 */
function _ownDjIdElement(scope: Root, id: string) {
    if (!scope) return null;
    const sel = `[dj-id="${CSS.escape(id)}"]`;
    const owned = (el: HTMLElement) => {
        for (let a: Element | null = el; a && a !== scope; a = a.parentElement) {
            if (a.matches(_NESTED_VIEW_SELECTOR)) return false;
        }
        return true;
    };
    // The first match is the usual answer, and querySelector stops there.
    const first = scope.querySelector(sel);
    if (!first || owned(first)) return first;
    for (const el of scope.querySelectorAll(sel)) if (owned(el)) return el;
    return null;
}

/**
 * The text node a `SetText` names by its parent's dj-id and its index among
 * the parent's significant children (#4001), or null, and `path` resolves it.
 * A text node has no dj-id of its own, so without these the client walked the
 * child lists from the root. Counting stops at the index: no child array.
 */
function _textNodeByParent(patch: Patch, rootEl: HTMLElement | null) {
    if (patch.d || typeof patch.parent_d !== 'string' || !Number.isInteger(patch.index)) return null;
    const parent = _ownDjIdElement(rootEl || getLiveViewRoot(), patch.parent_d);
    // Inside a [dj-virtual] list dj-ids are positional and rows are detached
    // (#2113): leave such a node to the path, which carries that guard.
    if (!parent || parent.closest('[dj-virtual]')) return null;
    const preserveWhitespace = isWhitespacePreserving(parent);
    let remaining = patch.index;
    for (let c = childHost(parent).firstChild; c; c = c.nextSibling) {
        if (!isSignificantChild(c, preserveWhitespace)) continue;
        if (remaining-- === 0) return c.nodeType === 3 || c.nodeType === 8 ? c : null;
    }
    return null;
}

export function getNodeByPath(path: number[], djustId: any = null, rootEl: any = null) {
    // Strategy 1: ID-based resolution (fast, reliable)
    if (djustId) {
        const scope = rootEl || document;
        const byId = scope.querySelector(`[dj-id="${CSS.escape(djustId)}"]`);
        if (byId) {
            return byId;
        }
        // ID not found - fall through to path-based. The #2113 guard is
        // applied AFTER resolution (see below), not here: whether the fallback
        // is safe depends on WHERE it lands, and suppressing on the id alone
        // drops legitimate patches.
        if (globalThis.djustDebug || window.DEBUG_MODE) {
            // Log without user data to avoid log injection
            if (globalThis.djustDebug) console.log('[LiveView] ID lookup failed, trying path fallback');
        }
    }

    // Strategy 2: Index-based path traversal (fallback)
    let node: any = rootEl || getLiveViewRoot();

    if (path.length === 0) {
        return node;
    }

    for (let i = 0; i < path.length; i++) {
        const index = path[i]; // eslint-disable-line security/detect-object-injection -- path is a server-provided integer array
        // Shared significant-child predicate (#1655) — MUST match
        // getSignificantChildren so path-based and index-based patch resolution
        // agree (the #1640 drift). Inside pre/code/textarea/script/style the
        // server counts every text node, whitespace-only ones included, so the
        // walk must too, or a path through one resolves the wrong node (#3012).
        const preserveWhitespace = isWhitespacePreserving(node);
        const children = Array.from(childHost(node).childNodes).filter((child) =>
            isSignificantChild(child as Node, preserveWhitespace)
        );

        if (index >= children.length) {
            if (globalThis.djustDebug || window.DEBUG_MODE) {
                // Explicit number coercion for safe logging
                const safeIndex = Number(index) || 0;
                const safeLen = Number(children.length) || 0;
                const parentTag = node.tagName || '#text';
                const parentId = node.getAttribute ? (node.getAttribute('dj-id') || node.id || '') : '';
                const parentDesc = parentId ? `${parentTag}#${parentId}` : parentTag;
                console.warn(`[LiveView] Path traversal failed at index ${safeIndex}, only ${safeLen} children (parent: ${parentDesc}). The DOM may have been modified by third-party JS, or a {% if %} block changed the node count.`);
            }
            return null;
        }

        // eslint-disable-next-line security/detect-object-injection
        node = children[index];
    }

    // #2113: the positional fallback resolved, but the patch carried a dj-id
    // that was NOT found. If the node it landed on lives inside a [dj-virtual]
    // container, that is the dangerous case — dj-ids are purely positional
    // (crates/djust_vdom/src/lib.rs), so a windowed list keeps a contiguous
    // block of ids that a drifted id collides with, and the patch would
    // silently mutate the WRONG ROW of the same list.
    //
    // Only then is it worth asking whether a virtual list holds the id
    // detached. Two reasons this check is here and not at the id-lookup
    // failure above:
    //   1. Correctness — suppressing on the id alone also drops a patch whose
    //      fallback legitimately lands on an unrelated live element elsewhere
    //      in the tree. Measured as a real regression against main.
    //   2. Cost — the holder lookup walks state.items, which is large by
    //      definition. Gating it on "the fallback landed inside a virtual
    //      container" keeps it off the ordinary stale-id path, which is
    //      routine during rapid re-render (21.7x slower without this gate).
    if (
        djustId &&
        node &&
        node.nodeType === 1 &&
        typeof node.closest === 'function' &&
        node.closest('[dj-virtual]') &&
        globalThis.djust &&
        typeof globalThis.djust._findVirtualListHolding === 'function' &&
        globalThis.djust._findVirtualListHolding(djustId, rootEl)
    ) {
        return null;
    }

    return node;
}

// SVG namespace and tags for proper element creation
const SVG_NAMESPACE = 'http://www.w3.org/2000/svg';
const MATHML_NAMESPACE = 'http://www.w3.org/1998/Math/MathML';
const HTML_NAMESPACE = 'http://www.w3.org/1999/xhtml';
const SVG_TAGS = new Set([
    'svg', 'path', 'circle', 'rect', 'line', 'polyline', 'polygon',
    'ellipse', 'g', 'defs', 'use', 'text', 'tspan', 'textPath',
    'clipPath', 'mask', 'pattern', 'marker', 'symbol', 'linearGradient',
    'radialGradient', 'stop', 'image', 'foreignObject', 'switch',
    'desc', 'title', 'metadata'
]);

// SVG_TAGS by lower-case name (a VNode carries the parser's name, e.g.
// `foreignObject`; the lookups below use the lower-cased name).
const SVG_TAGS_LOWER = new Set(Array.from(SVG_TAGS, (tag) => tag.toLowerCase()));

// MathML element names created in the MathML namespace (MathML Core plus
// the common presentation elements). Nothing in MathML runs script.
const MATHML_TAGS = new Set([
    'math', 'maction', 'annotation', 'annotation-xml', 'menclose', 'merror',
    'mfenced', 'mfrac', 'mglyph', 'mi', 'malignmark', 'mlabeledtr',
    'mmultiscripts', 'mn', 'mo', 'mover', 'mpadded', 'mphantom',
    'mprescripts', 'mroot', 'mrow', 'ms', 'mspace', 'msqrt', 'mstyle',
    'msub', 'msubsup', 'msup', 'mtable', 'mtd', 'mtext', 'mtr', 'munder',
    'munderover', 'none', 'semantics'
]);

// Allowed HTML tags for VDOM element creation (security: prevents script injection)
// This whitelist covers standard HTML elements; extend as needed
const ALLOWED_HTML_TAGS = new Set([
    // Document structure
    'html', 'head', 'body', 'div', 'span', 'main', 'section', 'article',
    'aside', 'header', 'footer', 'nav', 'figure', 'figcaption',
    // Text content
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'pre', 'code', 'blockquote',
    'hr', 'br', 'wbr', 'address',
    // Inline text
    'a', 'abbr', 'b', 'bdi', 'bdo', 'cite', 'data', 'dfn', 'em', 'i',
    'kbd', 'mark', 'q', 's', 'samp', 'small', 'strong', 'sub', 'sup',
    'time', 'u', 'var', 'del', 'ins',
    // Lists
    'ul', 'ol', 'li', 'dl', 'dt', 'dd', 'menu',
    // Tables
    'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption',
    'colgroup', 'col',
    // Forms
    'form', 'fieldset', 'legend', 'label', 'input', 'textarea', 'select',
    'option', 'optgroup', 'button', 'datalist', 'output', 'progress', 'meter',
    // Media
    'img', 'audio', 'video', 'source', 'track', 'picture', 'canvas',
    'iframe', 'embed', 'object', 'param', 'map', 'area',
    // Interactive
    'details', 'summary', 'dialog',
    // Other
    'template', 'slot', 'noscript'
]);

/**
 * Check if a DOM element is within an SVG context.
 * Used when creating new elements during patch application.
 */
function isInSvgContext(element: HTMLElement) {
    if (!element) return false;
    // Check if element itself or any ancestor is an SVG element
    let current: HTMLElement | null = element;
    while (current && current !== document.body) {
        if (current.namespaceURI === SVG_NAMESPACE) {
            return true;
        }
        current = current.parentElement;
    }
    return false;
}

/**
 * Create an SVG element by tag name (security: only creates whitelisted tags)
 * Uses a lookup object with factory functions to ensure only string literals
 * are passed to createElementNS.
 */
const SVG_ELEMENT_FACTORIES: Params = {
    'svg': () => document.createElementNS(SVG_NAMESPACE, 'svg'),
    'path': () => document.createElementNS(SVG_NAMESPACE, 'path'),
    'circle': () => document.createElementNS(SVG_NAMESPACE, 'circle'),
    'rect': () => document.createElementNS(SVG_NAMESPACE, 'rect'),
    'line': () => document.createElementNS(SVG_NAMESPACE, 'line'),
    'polyline': () => document.createElementNS(SVG_NAMESPACE, 'polyline'),
    'polygon': () => document.createElementNS(SVG_NAMESPACE, 'polygon'),
    'ellipse': () => document.createElementNS(SVG_NAMESPACE, 'ellipse'),
    'g': () => document.createElementNS(SVG_NAMESPACE, 'g'),
    'defs': () => document.createElementNS(SVG_NAMESPACE, 'defs'),
    'use': () => document.createElementNS(SVG_NAMESPACE, 'use'),
    'text': () => document.createElementNS(SVG_NAMESPACE, 'text'),
    'tspan': () => document.createElementNS(SVG_NAMESPACE, 'tspan'),
    'textPath': () => document.createElementNS(SVG_NAMESPACE, 'textPath'),
    'clipPath': () => document.createElementNS(SVG_NAMESPACE, 'clipPath'),
    'mask': () => document.createElementNS(SVG_NAMESPACE, 'mask'),
    'pattern': () => document.createElementNS(SVG_NAMESPACE, 'pattern'),
    'marker': () => document.createElementNS(SVG_NAMESPACE, 'marker'),
    'symbol': () => document.createElementNS(SVG_NAMESPACE, 'symbol'),
    'linearGradient': () => document.createElementNS(SVG_NAMESPACE, 'linearGradient'),
    'radialGradient': () => document.createElementNS(SVG_NAMESPACE, 'radialGradient'),
    'stop': () => document.createElementNS(SVG_NAMESPACE, 'stop'),
    'image': () => document.createElementNS(SVG_NAMESPACE, 'image'),
    'foreignObject': () => document.createElementNS(SVG_NAMESPACE, 'foreignObject'),
    'switch': () => document.createElementNS(SVG_NAMESPACE, 'switch'),
    'desc': () => document.createElementNS(SVG_NAMESPACE, 'desc'),
    'title': () => document.createElementNS(SVG_NAMESPACE, 'title'),
    'metadata': () => document.createElementNS(SVG_NAMESPACE, 'metadata'),
};

function createSvgElement(tagLower: string) {
    // eslint-disable-next-line security/detect-object-injection
    const factory = SVG_ELEMENT_FACTORIES[tagLower];
    return factory ? factory() : document.createElement('span');
}

/**
 * Create an HTML element by tag name (security: only creates whitelisted tags)
 * Uses a lookup object with factory functions to ensure only string literals
 * are passed to createElement.
 */
const HTML_ELEMENT_FACTORIES: Params = {
    // Document structure
    'html': () => document.createElement('html'),
    'head': () => document.createElement('head'),
    'body': () => document.createElement('body'),
    'div': () => document.createElement('div'),
    'span': () => document.createElement('span'),
    'main': () => document.createElement('main'),
    'section': () => document.createElement('section'),
    'article': () => document.createElement('article'),
    'aside': () => document.createElement('aside'),
    'header': () => document.createElement('header'),
    'footer': () => document.createElement('footer'),
    'nav': () => document.createElement('nav'),
    'figure': () => document.createElement('figure'),
    'figcaption': () => document.createElement('figcaption'),
    // Text content
    'h1': () => document.createElement('h1'),
    'h2': () => document.createElement('h2'),
    'h3': () => document.createElement('h3'),
    'h4': () => document.createElement('h4'),
    'h5': () => document.createElement('h5'),
    'h6': () => document.createElement('h6'),
    'p': () => document.createElement('p'),
    'pre': () => document.createElement('pre'),
    'code': () => document.createElement('code'),
    'blockquote': () => document.createElement('blockquote'),
    'hr': () => document.createElement('hr'),
    'br': () => document.createElement('br'),
    'wbr': () => document.createElement('wbr'),
    'address': () => document.createElement('address'),
    // Inline text
    'a': () => document.createElement('a'),
    'abbr': () => document.createElement('abbr'),
    'b': () => document.createElement('b'),
    'bdi': () => document.createElement('bdi'),
    'bdo': () => document.createElement('bdo'),
    'cite': () => document.createElement('cite'),
    'data': () => document.createElement('data'),
    'dfn': () => document.createElement('dfn'),
    'em': () => document.createElement('em'),
    'i': () => document.createElement('i'),
    'kbd': () => document.createElement('kbd'),
    'mark': () => document.createElement('mark'),
    'q': () => document.createElement('q'),
    's': () => document.createElement('s'),
    'samp': () => document.createElement('samp'),
    'small': () => document.createElement('small'),
    'strong': () => document.createElement('strong'),
    'sub': () => document.createElement('sub'),
    'sup': () => document.createElement('sup'),
    'time': () => document.createElement('time'),
    'u': () => document.createElement('u'),
    'var': () => document.createElement('var'),
    'del': () => document.createElement('del'),
    'ins': () => document.createElement('ins'),
    // Lists
    'ul': () => document.createElement('ul'),
    'ol': () => document.createElement('ol'),
    'li': () => document.createElement('li'),
    'dl': () => document.createElement('dl'),
    'dt': () => document.createElement('dt'),
    'dd': () => document.createElement('dd'),
    'menu': () => document.createElement('menu'),
    // Tables
    'table': () => document.createElement('table'),
    'thead': () => document.createElement('thead'),
    'tbody': () => document.createElement('tbody'),
    'tfoot': () => document.createElement('tfoot'),
    'tr': () => document.createElement('tr'),
    'th': () => document.createElement('th'),
    'td': () => document.createElement('td'),
    'caption': () => document.createElement('caption'),
    'colgroup': () => document.createElement('colgroup'),
    'col': () => document.createElement('col'),
    // Forms
    'form': () => document.createElement('form'),
    'fieldset': () => document.createElement('fieldset'),
    'legend': () => document.createElement('legend'),
    'label': () => document.createElement('label'),
    'input': () => document.createElement('input'),
    'textarea': () => document.createElement('textarea'),
    'select': () => document.createElement('select'),
    'option': () => document.createElement('option'),
    'optgroup': () => document.createElement('optgroup'),
    'button': () => document.createElement('button'),
    'datalist': () => document.createElement('datalist'),
    'output': () => document.createElement('output'),
    'progress': () => document.createElement('progress'),
    'meter': () => document.createElement('meter'),
    // Media
    'img': () => document.createElement('img'),
    'audio': () => document.createElement('audio'),
    'video': () => document.createElement('video'),
    'source': () => document.createElement('source'),
    'track': () => document.createElement('track'),
    'picture': () => document.createElement('picture'),
    'canvas': () => document.createElement('canvas'),
    'iframe': () => document.createElement('iframe'),
    'embed': () => document.createElement('embed'),
    'object': () => document.createElement('object'),
    'param': () => document.createElement('param'),
    'map': () => document.createElement('map'),
    'area': () => document.createElement('area'),
    // Interactive
    'details': () => document.createElement('details'),
    'summary': () => document.createElement('summary'),
    'dialog': () => document.createElement('dialog'),
    // Other
    'template': () => document.createElement('template'),
    'slot': () => document.createElement('slot'),
    'noscript': () => document.createElement('noscript'),
};

function createHtmlElement(tagLower: string) {
    // eslint-disable-next-line security/detect-object-injection
    const factory = HTML_ELEMENT_FACTORIES[tagLower];
    return factory ? factory() : document.createElement('span');
}

/**
 * The namespace a full page parse gives an element named `tag` that is a
 * child of `parent` (the tree-construction rules): `svg` / `math` start
 * SVG / MathML; inside SVG everything is SVG except below `foreignObject`,
 * `desc` and `title`, which hold HTML; inside MathML everything is MathML
 * except below `mi` / `mo` / `mn` / `ms` / `mtext` (HTML, apart from
 * `mglyph` / `malignmark`) and an `annotation-xml` with an HTML `encoding`
 * (HTML); `svg` inside another `annotation-xml` is SVG.
 *
 * @param {Element|null} parent
 * @param {string} tag
 * @returns {string} a namespace URI
 */
function _childElementNamespace(parent: Element|null, tag: string): string {
    const name = String(tag || '').toLowerCase();
    const htmlRules = () => {
        if (name === 'svg') return SVG_NAMESPACE;
        if (name === 'math') return MATHML_NAMESPACE;
        return HTML_NAMESPACE;
    };
    if (!parent || parent.nodeType !== 1) return htmlRules();
    const parentName = parent.localName;
    if (parent.namespaceURI === SVG_NAMESPACE) {
        if (parentName === 'foreignObject' || parentName === 'desc' || parentName === 'title') {
            return htmlRules();
        }
        return SVG_NAMESPACE;
    }
    if (parent.namespaceURI === MATHML_NAMESPACE) {
        if (['mi', 'mo', 'mn', 'ms', 'mtext'].includes(parentName)) {
            return name === 'mglyph' || name === 'malignmark' ? MATHML_NAMESPACE : htmlRules();
        }
        if (parentName === 'annotation-xml') {
            const encoding = String(parent.getAttribute('encoding') || '').toLowerCase();
            if (encoding === 'text/html' || encoding === 'application/xhtml+xml') return htmlRules();
            return name === 'svg' ? SVG_NAMESPACE : MATHML_NAMESPACE;
        }
        return MATHML_NAMESPACE;
    }
    return htmlRules();
}

/**
 * Create an SVG or MathML element for an allow-listed name. A foreign
 * element is inert whatever its name (an SVG `iframe` is not a frame), which
 * is what the full render has there.
 */
function _createForeignElement(namespace: string, tag: string) {
    try {
        return document.createElementNS(namespace, tag);
    } catch (_e) {
        return document.createElement('span');
    }
}

/**
 * The namespace context for the children of a `<span>` that stands in for
 * an SVG or MathML element outside the allow lists (`filter`, `fe*`,
 * `animate`, `mstack`, an unknown name). Such an element is never an HTML or
 * text integration point (those names are allow-listed), so its children
 * are in its own namespace: a detached, never-inserted `g` / `mrow` gives
 * `_childElementNamespace` exactly that. Without it the children were
 * created under the HTML `<span>`, so an `<iframe>` or `<a>` there was HTML.
 *
 * @param {string} namespace
 * @returns {Element}
 */
function _foreignPlaceholderContext(namespace: string): Element {
    return document.createElementNS(namespace, namespace === SVG_NAMESPACE ? 'g' : 'mrow');
}

/**
 * Create a DOM node from a virtual node (VDOM).
 * SECURITY NOTE: vnode data comes from the trusted server (Django templates
 * rendered server-side). This is the standard LiveView pattern where the
 * server controls all HTML structure via VDOM patches.
 *
 * `context` is the element the node is inserted into: its namespace decides
 * the node's (`_childElementNamespace`), so an element inside `<svg>` or
 * `<math>` is SVG or MathML, as in the full render. A boolean (the older
 * "inside SVG" flag) keeps the name-based choice.
 */
export function createNodeFromVNode(vnode: any, context: any = false) {
    // A template's contents fragment is an HTML context of its own.
    if (context && typeof context === 'object' && context.nodeType === 11) context = false;
    const parentEl = context && typeof context === 'object' ? context : null;
    const inSvgContext = parentEl ? isInSvgContext(parentEl) : !!context;
    if (vnode.tag === '#text') {
        return document.createTextNode(vnode.text || '');
    }
    // Handle comment nodes — Rust emits <!--dj-if--> placeholders for
    // {% if %} blocks that evaluate to False (#559).
    if (vnode.tag === '#comment') {
        return document.createComment(vnode.text || '');
    }

    // Validate tag name against whitelist (security: prevents script injection)
    // Convert to lowercase for consistent matching
    const tagLower = String(vnode.tag || '').toLowerCase();

    // Check if tag is in our whitelists
    const isSvgTag = SVG_TAGS.has(tagLower);
    const isAllowedHtml = ALLOWED_HTML_TAGS.has(tagLower);
    // (#1255) Web Components: per the HTML spec, custom elements MUST contain
    // a hyphen in their tag name. The hyphen rule is a safe, spec-grounded
    // discriminator — `document.createElement` rejects malformed tag names
    // outright, and the server is the source of truth for emitted markup
    // (standard LiveView trust model). This unblocks Shoelace, Lit, Stencil,
    // model-viewer, etc. without weakening the allow-listed core tags.
    const isCustomElement = tagLower.includes('-');
    // (#1255) Optional opt-in extension hook for non-hyphenated proprietary
    // tags (rare). App code can populate `window.djustAllowedTags` with a
    // Set of additional tag names to allow.
    const isUserAllowed = typeof window !== 'undefined'
        && window.djustAllowedTags
        && typeof window.djustAllowedTags.has === 'function'
        && window.djustAllowedTags.has(tagLower);

    // Determine SVG context for child element creation
    const useSvgNamespace = isSvgTag || inSvgContext;

    // The namespace the full render gives this element (only when the
    // parent element is known).
    const namespace = parentEl ? _childElementNamespace(parentEl, vnode.tag) : null;
    const isAllowedForeign = SVG_TAGS_LOWER.has(tagLower) || MATHML_TAGS.has(tagLower)
        || isAllowedHtml || isCustomElement || isUserAllowed;

    // Security: Only pass whitelisted string literals to createElement
    // If not in whitelist, use 'span' as a safe fallback
    let elem;
    // The namespace of a foreign element that a `<span>` placeholder stands
    // in for (its children are created in that namespace).
    let placeholderNamespace = null;
    if ((namespace === SVG_NAMESPACE && !isSvgTag) || namespace === MATHML_NAMESPACE) {
        // An SVG or MathML element other than the SVG tags below: created
        // in that namespace, so an allow-listed HTML name there (`iframe`,
        // `a`, `form`) is the inert foreign element the full render has.
        if (isAllowedForeign) {
            elem = _createForeignElement(namespace, String(vnode.tag));
        } else {
            elem = document.createElement('span');
            placeholderNamespace = namespace;
        }
    } else if (isSvgTag) {
        // SVG tag: use switch for known values only
        elem = createSvgElement(tagLower);
    } else if (isAllowedHtml) {
        // HTML tag: use switch for known values only
        elem = createHtmlElement(tagLower);
    } else if (isCustomElement || isUserAllowed) {
        // (#1255) Web Component or user-allow-listed tag. The browser's
        // createElement validates the tag name format — invalid tag names
        // throw `InvalidCharacterError`, which is a hard failure rather
        // than a silent bypass. Wrap in try/catch so a malformed tag still
        // falls back to <span> safely.
        try {
            elem = document.createElement(tagLower);
        } catch (_e) {
            if (globalThis.djustDebug) {
                console.warn('[LiveView] createElement threw for tag %s; using span placeholder', tagLower);
            }
            elem = document.createElement('span');
        }
    } else {
        // Unknown tag - use safe span placeholder
        if (globalThis.djustDebug) {
            console.warn('[LiveView] Blocked unknown tag, using span placeholder');
        }
        elem = document.createElement('span');
    }

    if (vnode.attrs) {
        for (const [key, value] of Object.entries(vnode.attrs)) {
            // Set all attributes on the element (including dj-* attributes).
            // Event listeners for dj-* attributes are attached by bindLiveViewEvents()
            // after patches are applied, which already uses _markHandlerBound to
            // prevent double-binding on subsequent calls.
            if (key === 'value' && (elem.tagName === 'INPUT' || elem.tagName === 'TEXTAREA')) {
                elem.value = value;
            } else if (key === 'checked' && elem.tagName === 'INPUT') {
                elem.checked = true;
            } else if (key === 'selected' && elem.tagName === 'OPTION') {
                elem.selected = true;
            }
            elem.setAttribute(key, value);

            // Note: dj-* event listeners are attached by bindLiveViewEvents() after
            // patch application. Do NOT pre-mark elements here — that would prevent
            // bindLiveViewEvents() from ever attaching the listener.
        }
    }

    if (vnode.children) {
        // Pass the context to children so nested SVG / MathML elements are
        // created correctly: the element itself when the parent was known,
        // else the SVG flag. Below a placeholder for a foreign element, the
        // context is an element of that namespace, not the HTML `<span>`.
        const childContext = placeholderNamespace
            ? _foreignPlaceholderContext(placeholderNamespace)
            : (parentEl ? elem : useSvgNamespace);
        const host = childHost(elem);
        for (const child of vnode.children) {
            host.appendChild(createNodeFromVNode(child, childContext));
        }
    }

    // For textareas, set .value from text content (textContent alone doesn't set displayed value)
    if (elem.tagName === 'TEXTAREA') {
        elem.value = elem.textContent || '';
    }

    return elem;
}

/**
 * Handle dj-update attribute for efficient list updates with temporary_assigns.
 *
 * When using temporary_assigns in djust LiveViews, the server clears large collections
 * from memory after each render. This function ensures the client preserves existing
 * DOM elements and only adds new content.
 *
 * Supported dj-update values:
 *   - "append": Add new children to the end (e.g., chat messages, feed items)
 *   - "prepend": Add new children to the beginning (e.g., notifications)
 *   - "replace": Replace all content (default behavior)
 *   - "ignore": Don't update this element at all (for user-edited content)
 *
 * Example template usage:
 *   <ul dj-update="append" id="messages">
 *     {% for msg in messages %}
 *       <li id="msg-{{ msg.id }}">{{ msg.content }}</li>
 *     {% endfor %}
 *   </ul>
 *
 * @param {HTMLElement} existingRoot - The current DOM root
 * @param {HTMLElement} newRoot - The new content from server
 */
/**
 * Flag set by handleServerResponse when applying broadcast patches.
 * When true, preserveFormValues skips saving/restoring the focused
 * element so remote content (from other users) takes effect.
 *
 * `let` (NOT const) — 02-response-handler.ts reassigns on broadcast
 * frames; ESLint's per-file analysis can't see the cross-module
 * reassignment (#1351).
 */
// eslint-disable-next-line prefer-const
let _isBroadcastUpdate = false;
/** Other modules cannot assign an import, so they call this. */
export function setBroadcastUpdate(value: typeof _isBroadcastUpdate) { _isBroadcastUpdate = value; }

/**
 * Broadcast textarea value-sync (#1601) with per-field opt-out (#1991).
 *
 * After a broadcast (``push_to_view``) patch lands, a shared/collaborative
 * ``<textarea>``'s ``.value`` must be synced from its (server-updated)
 * ``.textContent`` so a peer's edit shows — VDOM patches update
 * ``textContent`` directly, and ``.value`` diverges from ``.textContent``
 * once the user has typed. But a textarea marked ``dj-update="ignore"`` is
 * declared client-owned: an unrelated broadcast (e.g. a peer's message in a
 * different conversation) must NOT wipe its unsent draft.
 *
 * Both broadcast-sweep call sites route through here so the opt-out lives in
 * exactly one place (parallel-path-drift cure, #1646):
 *   - this module's ``preserveFormValues`` innerHTML-replacement path
 *   - ``02-response-handler.ts``'s ``applyPatches`` broadcast path
 *
 * @param {Element|null} root - The LiveView root (or container) to sweep.
 */
export function syncBroadcastTextareas(root: Element|null) {
    if (!root) return;
    root.querySelectorAll('textarea').forEach(el => {
        // dj-update="ignore" — client-owned; a broadcast must never
        // overwrite this field's value (#1991).
        if (el.getAttribute('dj-update') === 'ignore') return;
        el.value = el.textContent || '';
    });
}

/**
 * Preserve form values across innerHTML replacement.
 *
 * innerHTML destroys the DOM, creating new elements. For the focused
 * element we save and restore the user's in-progress value + cursor.
 * For all textareas, we sync .value from textContent after replacement
 * (innerHTML only sets the DOM attribute, not the JS property).
 *
 * Matching strategy: id → name → positional index within container.
 */
export function preserveFormValues(container: HTMLElement, updateFn: () => void) {
    const active = document.activeElement;
    let saved: any = null;

    // Skip saving focused element for broadcast (remote) updates —
    // the server content from another user should take effect. Fields
    // opting out via dj-update="ignore" are skipped by the sweep (#1991).
    if (_isBroadcastUpdate) {
        updateFn();
        syncBroadcastTextareas(container);
        return;
    }

    // Only save the focused form element (user is actively editing)
    if (active && container.contains(active) &&
        (active.tagName === 'TEXTAREA' || active.tagName === 'INPUT' || active.tagName === 'SELECT')) {
        saved = { tag: active.tagName.toLowerCase(), originalName: (active as FormField).name };
        // Build a matching key: prefer id, then name, then positional index
        if (active.id) {
            saved.findBy = 'id';
            saved.key = active.id;
        } else if ((active as FormField).name) {
            saved.findBy = 'name';
            saved.key = (active as FormField).name;
        } else {
            // Positional: find index among same-tag siblings in container
            saved.findBy = 'index';
            const siblings = container.querySelectorAll(active.tagName.toLowerCase());
            saved.key = Array.from(siblings).indexOf(active as HTMLElement);
        }
        if (active.tagName === 'TEXTAREA') {
            saved.value = (active as FormField).value;
            saved.selStart = (active as FormField).selectionStart;
            saved.selEnd = (active as FormField).selectionEnd;
        } else if ((active as FormField).type === 'checkbox' || (active as FormField).type === 'radio') {
            saved.checked = (active as FormField).checked;
        } else {
            saved.value = (active as FormField).value;
        }
    }

    updateFn();

    // Sync all textarea .value from textContent (innerHTML doesn't set .value)
    container.querySelectorAll('textarea').forEach((el: FormField) => {
        el.value = el.textContent || '';
    });

    // Restore the focused element's value
    if (saved) {
        let el = null;
        if (saved.findBy === 'id') {
            el = container.querySelector(`#${CSS.escape(saved.key)}`);
        } else if (saved.findBy === 'name') {
            el = container.querySelector(`[name="${CSS.escape(saved.key)}"]`);
        } else {
            // Positional fallback
            const candidates = container.querySelectorAll(saved.tag);
            el = candidates[saved.key] || null;
        }
        if (el) {
            if (saved.tag === 'textarea') {
                (el as FormField).value = saved.value;
                try { (el as FormField).setSelectionRange!(saved.selStart, saved.selEnd); } catch (_e) { /* */ }
                el.focus();
            } else if ((el as FormField).type === 'checkbox' || (el as FormField).type === 'radio') {
                (el as FormField).checked = saved.checked;
            } else if (saved.value !== undefined) {
                (el as FormField).value = saved.value;
            }
        }
    }
}

// Notify once per synchronous DOM update, before even snapshotting children.
// Morph recursion and dj-update recursion share the same lifecycle boundary.
let _hookUpdateDepth = 0;
function _withBeforeUpdateHooks(root: Root, mutate: () => any) {
    const outermost = _hookUpdateDepth++ === 0;
    try {
        if (outermost && root && window.djust
            && typeof window.djust.beforeUpdateHooks === 'function') {
            window.djust.beforeUpdateHooks(root);
        }
        return mutate();
    } finally {
        _hookUpdateDepth--;
    }
}

/**
 * Morph existing DOM children to match desired DOM children.
 * Preserves existing elements (and their event listeners) where possible.
 *
 * Matching per child:
 *   1. If desired child has an id → find existing child with same id (keyed)
 *   2. If current existing child has same tag and neither has an id → reuse
 *   3. Otherwise → clone desired child and insert
 *
 * Unmatched existing children are removed after the walk.
 *
 * @param {Element} existing - Current live DOM parent
 * @param {Element} desired  - Target DOM parent (parsed from server HTML)
 */
export function morphChildren(existing: Element, desired: Element) {
    return _withBeforeUpdateHooks(existing as Root, () => _morphChildrenInner(existing as HTMLElement, desired as HTMLElement));
}

function _morphChildrenInner(existing: HTMLElement, desired: HTMLElement) {
    let existingNodes = Array.from(existing.childNodes);
    const desiredNodes = Array.from(desired.childNodes);

    // #3302: `<body>` as the root holds nodes the server did not render
    // (injected scripts, debug UI, extension nodes). Once the server's elements
    // carry a dj-id, a body child without one is foreign: left out of the
    // alignment and never removed. Before the first mount nothing is stamped,
    // so the prerendered DOM is aligned as usual and unmatched ELEMENTS are
    // kept instead of removed (the foreign ones follow the template's content).
    let keepUnmatchedElements = false;
    let tailAnchor = null;
    if (existing === document.body && pageRootIsBody()) {
        if (bodyHasStampedChildren()) {
            const owned = existingNodes.filter((n) => !isForeignBodyChild(n as HTMLElement));
            const lastOwned = owned.length ? existingNodes.indexOf(owned[owned.length - 1]) : -1;
            tailAnchor = existingNodes.slice(lastOwned + 1).find((n) => isForeignBodyChild(n as HTMLElement)) || null;
            existingNodes = owned;
        } else {
            // Not stamped yet: an existing element is plausibly the server's
            // when the server renders an element it could be (same id, or same
            // tag where neither has an id). Anything else (an extension's node
            // with its own id, a dev toolbar) is foreign and stays where it is.
            const ids = new Set();
            const tags = new Set();
            for (const d of desiredNodes) {
                if (d.nodeType !== Node.ELEMENT_NODE) continue;
                if ((d as HTMLElement).id) ids.add((d as HTMLElement).id); else tags.add((d as HTMLElement).tagName);
            }
            existingNodes = existingNodes.filter((n) =>
                n.nodeType !== Node.ELEMENT_NODE ||
                ((n as HTMLElement).id ? ids.has((n as HTMLElement).id) : tags.has((n as HTMLElement).tagName)));
            keepUnmatchedElements = true;
        }
    }

    // #1724: whether this parent preserves whitespace (<pre>/<code>/<textarea>
    // /<script>/<style>). Inside such elements EVERY text node is significant
    // and must NOT be skipped during element alignment.
    const preserveWhitespace = isWhitespacePreserving(existing);

    // Index existing elements by id for O(1) keyed lookup
    const existingById = new Map();
    for (const node of existingNodes) {
        if (node.nodeType === Node.ELEMENT_NODE && (node as HTMLElement).id) {
            existingById.set((node as HTMLElement).id, node);
        }
    }

    const matched = new Set();
    let eIdx = 0;

    for (const dNode of desiredNodes) {
        // Advance past already-matched existing nodes
        // eslint-disable-next-line security/detect-object-injection
        while (eIdx < existingNodes.length && matched.has(existingNodes[eIdx])) {
            eIdx++;
        }
        // eslint-disable-next-line security/detect-object-injection
        let eNode = eIdx < existingNodes.length ? existingNodes[eIdx] : null;

        // #1724: whitespace text-node alignment. Real SSR HTML parsed into the
        // DOM via innerHTML carries inter-element whitespace text nodes (the
        // newlines/indentation between sibling elements). When the desired
        // node is an element but the positional existing node is an
        // insignificant whitespace-only text node, the old code fell through
        // every element-matching strategy (they all require
        // eNode.nodeType === ELEMENT_NODE) to Strategy 3 — clone+insert — and
        // then removed the real existing element in the unmatched-cleanup
        // loop. That is the wholesale remove+add the reporter observed (a
        // Chart.js <canvas> on the existing subtree went blank because its
        // ancestor element was replaced rather than morphed in place).
        //
        // Fix: when the desired node is an element OR a dj-if boundary comment
        // (a significant child), skip past any insignificant whitespace-only
        // existing text nodes so the strategies align on the next real
        // existing element/marker. Skipped whitespace nodes stay unmatched and
        // are pruned by the cleanup loop (they are reinserted from the desired
        // side when the desired side carries its own whitespace). Significant
        // text (preserveWhitespace, NBSP, non-blank) and dj-if comment markers
        // are NOT skipped — isSignificantChild owns that rule (shared with the
        // path/index resolvers, #1655/#1678).
        const dNodeIsSignificantElementish =
            dNode.nodeType === Node.ELEMENT_NODE ||
            (dNode.nodeType === Node.COMMENT_NODE && isDjIfComment(dNode.textContent!));
        if (dNodeIsSignificantElementish) {
            // #2999: skip ANY whitespace-only text, including a counted " ":
            // an element never matches a text node, and a stray prerendered
            // " " must not push later elements through clone+insert.
            while (eNode &&
                   eNode.nodeType === Node.TEXT_NODE &&
                   !matched.has(eNode) &&
                   !preserveWhitespace &&
                   !(/[^ \t\n\r\f]/.test(eNode.textContent!))) {
                eIdx++;
                // eslint-disable-next-line security/detect-object-injection
                eNode = eIdx < existingNodes.length ? existingNodes[eIdx] : null;
            }
        }

        // --- Text node ---
        if (dNode.nodeType === Node.TEXT_NODE) {
            if (eNode && eNode.nodeType === Node.TEXT_NODE && !matched.has(eNode)) {
                if (eNode.textContent !== dNode.textContent) {
                    eNode.textContent = dNode.textContent;
                }
                matched.add(eNode);
                eIdx++;
            } else {
                existing.insertBefore(document.createTextNode(dNode.textContent!), eNode || tailAnchor);
            }
            continue;
        }

        // --- Comment node ---
        if (dNode.nodeType === Node.COMMENT_NODE) {
            if (eNode && eNode.nodeType === Node.COMMENT_NODE && !matched.has(eNode)) {
                if (eNode.textContent !== dNode.textContent) {
                    eNode.textContent = dNode.textContent;
                }
                matched.add(eNode);
                eIdx++;
            } else {
                existing.insertBefore(document.createComment(dNode.textContent!), eNode || tailAnchor);
            }
            continue;
        }

        // --- Element node ---
        if (dNode.nodeType !== Node.ELEMENT_NODE) {
            continue;
        }

        const dId = (dNode as HTMLElement).id || null;

        // Strategy 1: Match by id (keyed element)
        if (dId && existingById.has(dId)) {
            const match = existingById.get(dId);
            existingById.delete(dId);
            matched.add(match);
            if (match !== eNode) {
                // Move keyed element into correct position
                _moveNode(existing, match, eNode || tailAnchor);
            } else {
                eIdx++;
            }
            morphElement(match, dNode as Element);
            continue;
        }

        // Strategy 2: Same tag, no ids on either side — reuse in place
        if (eNode && eNode.nodeType === Node.ELEMENT_NODE &&
            (eNode as HTMLElement).tagName === (dNode as HTMLElement).tagName &&
            !dId && !(eNode as HTMLElement).id && !matched.has(eNode)) {
            matched.add(eNode);
            morphElement(eNode as Element, dNode as Element);
            eIdx++;
            continue;
        }

        // Strategy 3: No match — clone desired child and insert
        existing.insertBefore(dNode.cloneNode(true), eNode || tailAnchor);
    }

    // Remove unmatched existing children
    for (const node of existingNodes) {
        if (!matched.has(node) && node.parentNode === existing) {
            if (keepUnmatchedElements && node.nodeType === Node.ELEMENT_NODE) continue;
            if (node.nodeType === Node.ELEMENT_NODE
                && globalThis.djust
                && typeof globalThis.djust.maybeDeferRemoval === 'function'
                && globalThis.djust.maybeDeferRemoval(node as HTMLElement)) {
                continue;
            }
            teardownPollsIn(node);
            existing.removeChild(node);
        }
    }
}

/**
 * Morph a single element to match a desired element.
 * Updates attributes and recurses into children.
 * Preserves event listeners on the existing element.
 *
 * @param {Element} existing - Current live DOM element
 * @param {Element} desired  - Target element to match
 */
export function morphElement(existing: Element, desired: Element) {
    return _withBeforeUpdateHooks(existing as Root, () => _morphElementInner(existing as FormField, desired as FormField));
}

function _morphElementInner(existing: FormField, desired: FormField) {
    // Tag mismatch — replace entirely
    if (existing.tagName !== desired.tagName) {
        // Stop the polls of the replaced subtree (prevents orphaned intervals)
        teardownPollsIn(existing);
        // Clean up scoped (window/document) listeners before replacing
        _cleanupScopedListeners(existing);
        if (globalThis.djust && typeof globalThis.djust.maybeDeferRemoval === 'function'
            && existing.nodeType === Node.ELEMENT_NODE
            && existing.hasAttribute('dj-remove')) {
            // If a removal is already pending for this element, the replacement
            // node was inserted by the prior patch — skip to avoid duplicates.
            const alreadyPending = globalThis.djust.djRemove
                && globalThis.djust.djRemove._pendingRemovals
                && globalThis.djust.djRemove._pendingRemovals.has(existing);
            if (alreadyPending) {
                return;
            }
            const newNode = desired.cloneNode(true);
            existing.parentNode!.insertBefore(newNode, existing);
            if (globalThis.djust.maybeDeferRemoval(existing)) {
                return;
            }
            // Declined — fall through to the normal replace (newNode
            // already inserted, drop duplicate first).
            existing.parentNode!.removeChild(newNode);
        }
        existing.parentNode!.replaceChild(desired.cloneNode(true), existing);
        return;
    }

    // dj-update="ignore" — skip entirely
    if (existing.getAttribute('dj-update') === 'ignore') {
        _reconcileIgnoredOwnedChildren(existing, desired);
        return;
    }

    // --- Sync attributes ---
    // Remove attributes not present in desired.
    // Exception: canvas width/height are set by scripts (e.g. Chart.js) and must
    // not be removed — doing so resets the canvas context and clears drawn content.
    // Also: attributes listed in dj-ignore-attrs are client-owned — the morph
    // path must not remove or overwrite them (mirrors the SetAttr guard at
    // line ~1199, which only covered individual attribute patches).
    const isCanvas = existing.tagName === 'CANVAS';
    const _isIgnored = (globalThis.djust && typeof globalThis.djust.isIgnoredAttr === 'function')
        ? globalThis.djust.isIgnoredAttr
        : null;
    const localAttrs = window.djust._localBindings?.captureMorph(existing, desired);
    for (let i = existing.attributes.length - 1; i >= 0; i--) {
        // eslint-disable-next-line security/detect-object-injection
        const name = existing.attributes[i].name;
        if (!desired.hasAttribute(name)) {
            if (localAttrs?.has(name)) continue;
            if (isCanvas && (name === 'width' || name === 'height')) continue;
            // The address the client gave a view's container is not the
            // server's to remove: a page mount that morphs the container's
            // ancestors (a `<body>` root holds every lazy view) must keep it.
            if (name === 'data-djust-target' && existing.hasAttribute('dj-view')) continue;
            if (_isIgnored && _isIgnored(existing, name)) continue;
            // An open native dialog (#4286): `showModal()` put `open` there and
            // the server never renders it, so a full-page morph would close the
            // dialog. 35-dj-dialog.ts owns `open` while the server says
            // dj-dialog="open"; otherwise (dj-dialog="close", or none) the
            // morph removes `open` as before.
            if (name === 'open' && existing.tagName === 'DIALOG' &&
                (desired.getAttribute('dj-dialog') || '').trim().toLowerCase() === 'open') continue;
            existing.removeAttribute(name);
        }
    }
    // Set/update attributes from desired
    for (const attr of desired.attributes) {
        if (localAttrs?.has(attr.name)) continue;
        if (_isIgnored && _isIgnored(existing, attr.name)) continue;
        if (existing.getAttribute(attr.name) !== attr.value) {
            existing.setAttribute(attr.name, attr.value);
        }
    }

    // --- Form element value sync ---
    const isFocused = document.activeElement === existing;
    // Skip value sync for focused inputs to preserve what the user is typing,
    // UNLESS the input's identity changed (different name = different field)
    // OR the field opts in to server-authoritative values via dj-force-value
    // (#1990). The force check is lazy — it only runs when we would otherwise
    // skip (focused, non-broadcast, same name), keeping the hot path cheap —
    // and applies EXACTLY when the attribute is explicitly present, so the
    // default focused-field behavior is unchanged for every other field.
    // Enables an Enter-to-send composer (no blur) to be cleared/overwritten
    // by its handler while still focused. Covers INPUT/SELECT/TEXTAREA alike.
    const nameChanged = existing.getAttribute('name') !== desired.getAttribute('name');
    const skipValue = isFocused && !_isBroadcastUpdate && !nameChanged
        && !existing.hasAttribute('dj-force-value')
        && !desired.hasAttribute('dj-force-value');

    if (existing.tagName === 'INPUT' && !skipValue) {
        if (existing.type === 'checkbox' || existing.type === 'radio') {
            existing.checked = desired.checked;
        } else {
            const newVal = desired.value || desired.getAttribute('value') || '';
            if (existing.value !== newVal) {
                existing.value = newVal;
            }
        }
    } else if (existing.tagName === 'SELECT' && !skipValue) {
        const newVal = desired.value;
        if (existing.value !== newVal) {
            existing.value = newVal;
        }
    }

    // --- Recurse into children ---
    // dj-update="append"/"prepend" accumulate children server-side;
    // morphing would remove them, so skip child recursion
    const updateMode = existing.getAttribute('dj-update');
    if (updateMode === 'append' || updateMode === 'prepend') {
        return;
    }

    // A template's children are its `.content` (both sides parsed as HTML).
    morphChildren(childHost(existing), childHost(desired));

    // Sync textarea .value from textContent after children are morphed
    // (.value and .textContent diverge after initial render)
    if (existing.tagName === 'TEXTAREA' && !skipValue) {
        existing.value = existing.textContent || '';
    }
}

export function applyDjUpdateElements(existingRoot: HTMLElement, newRoot: HTMLElement) {
    return _withBeforeUpdateHooks(existingRoot, () => _applyDjUpdateElementsInner(existingRoot, newRoot));
}

function _applyDjUpdateElementsInner(existingRoot: HTMLElement, newRoot: HTMLElement) {
    // Find all elements with dj-update attribute in the new content
    const djUpdateElements = newRoot.querySelectorAll('[dj-update]');

    // First pass: an append/prepend container merges the server's new rows
    // into the ones it accumulated. The morph below keeps them: it does not
    // recurse into such a container's children.
    for (const newElement of djUpdateElements) {
        const updateMode = newElement.getAttribute('dj-update');
        const elementId = newElement.id;

        if (!elementId) {
            console.warn('[LiveView:dj-update] Element with dj-update must have an id:', newElement);
            continue;
        }
        if (updateMode !== 'append' && updateMode !== 'prepend') continue;

        const existingElement = existingRoot.querySelector(`#${CSS.escape(elementId)}`);
        if (!existingElement) {
            // Element doesn't exist yet: the morph below creates it
            continue;
        }
        const existingChildIds = new Set(
            Array.from(existingElement.children)
                .map(child => child.id)
                .filter(id => id)
        );
        const added = Array.from(newElement.children)
            .filter(child => child.id && !existingChildIds.has(child.id));
        if (updateMode === 'append') {
            for (const newChild of added) existingElement.appendChild(newChild.cloneNode(true));
        } else {
            const firstExisting = existingElement.firstChild;
            for (const newChild of added.reverse()) {
                existingElement.insertBefore(newChild.cloneNode(true), firstExisting);
            }
        }
        if (globalThis.djustDebug && added.length) {
            djLog(`[LiveView:dj-update] ${updateMode}ed ${added.length} to #${elementId}`);
        }
    }

    // The morph below matches ids only among one parent's children; id-less
    // elements match by position. When id-less siblings before a container's
    // id-less ancestor are added or removed, that ancestor is morphed into the
    // wrong desired node, and the container is removed and re-created from the
    // server's copy, losing the rows or client children it holds. So record
    // every append/prepend/ignore container the answer also renders, and put
    // it back afterwards (#4283).
    const kept = new Map();
    for (const newElement of djUpdateElements) {
        const updateMode = newElement.getAttribute('dj-update');
        if (!newElement.id || (updateMode !== 'append' && updateMode !== 'prepend' && updateMode !== 'ignore')) {
            continue;
        }
        const existingElement = existingRoot.querySelector(`#${CSS.escape(newElement.id)}`);
        if (existingElement) kept.set(newElement.id, { existingElement, newElement });
    }

    // Then the whole tree, as an answer without dj-update is (#4283): every
    // node is morphed, with or without an id. morphElement keeps an
    // ignore container's client-owned children (reconciling only embedded
    // views), does not recurse into append/prepend containers, and morphs a
    // replace container. The id-only pass this replaces dropped a change to
    // any top-level child without an id.
    morphChildren(existingRoot, newRoot);

    for (const [id, { existingElement, newElement }] of kept) {
        const current = existingRoot.querySelector(`#${CSS.escape(id)}`);
        if (!current || current === existingElement) continue;
        current.replaceWith(existingElement);
        // Attributes follow the answer; the children keep their rule.
        morphElement(existingElement, newElement);
    }
}

/**
 * Stamp dj-id attributes from server HTML onto existing pre-rendered DOM.
 * This avoids replacing innerHTML (which destroys whitespace in code blocks).
 * Walks both trees in parallel and copies dj-id from server elements to DOM elements.
 * Note: serverHtml is trusted (comes from our own WebSocket mount response).
 */
export function _stampDjIds(serverHtml: string, container?: HTMLElement | null) {
    if (!container) {
        container = findPageViewContainer() as HTMLElement || // #2632
                    document.querySelector('[dj-root]:not(html):not(head)');
    }
    if (!container) return;

    const parser = new DOMParser();
    // codeql[js/xss] -- serverHtml is rendered by the trusted Django/Rust template engine
    const doc = parser.parseFromString('<div>' + serverHtml + '</div>', 'text/html');
    const serverRoot = doc.body.firstChild;

    function stampRecursive(domNode: HTMLElement, serverNode: any) {
        if (!domNode || !serverNode) return;
        if (serverNode.nodeType !== Node.ELEMENT_NODE || domNode.nodeType !== Node.ELEMENT_NODE) return;

        // Bail out if structure diverges (e.g. browser extension injected elements)
        if (domNode.tagName !== serverNode.tagName) return;

        const djId = serverNode.getAttribute('dj-id');
        if (djId) {
            domNode.setAttribute('dj-id', djId);
        }
        // Also stamp data-dj-src (template source mapping) if present
        const djSrc = serverNode.getAttribute('data-dj-src');
        if (djSrc) {
            domNode.setAttribute('data-dj-src', djSrc);
        }

        // Walk children in parallel (element nodes only)
        const domChildren = Array.from(domNode.children);
        const serverChildren = Array.from(serverNode.children);
        const len = Math.min(domChildren.length, serverChildren.length);
        for (let i = 0; i < len; i++) {
            // eslint-disable-next-line security/detect-object-injection
            stampRecursive((domChildren[i]) as HTMLElement, serverChildren[i]);
        }
    }

    // Walk container children vs server root children
    const domChildren = Array.from(container.children);
    const serverChildren = Array.from((serverRoot as HTMLElement).children);
    const len = Math.min(domChildren.length, serverChildren.length);
    for (let i = 0; i < len; i++) {
        // eslint-disable-next-line security/detect-object-injection
        stampRecursive((domChildren[i]) as HTMLElement, serverChildren[i]);
    }
}

/**
 * Get significant children (elements and non-whitespace text nodes).
 * Every text child of a <pre>, <code>, <textarea>, <script> or <style> counts
 * (see isWhitespacePreserving).
 */
export function getSignificantChildren(node: Node) {
    const preserveWhitespace = isWhitespacePreserving(node as HTMLElement);

    // Shared significant-child predicate (#1655) — see getNodeByPath; passing
    // preserveWhitespace keeps the pre/code/textarea behavior.
    return Array.from(childHost(node as HTMLElement).childNodes).filter((child) =>
        isSignificantChild(child as Node, preserveWhitespace)
    );
}

// --- DOM shape (#4108) -------------------------------------------------------
// A checksum of the tree under a view's root: what sits where. For each node
// in document order: an element's tag and attributes (sorted by name) and its
// children, a text child's text (whitespace runs collapsed), a dj-if marker.
// Which nodes count is getSignificantChildren's rule, the one patch paths are
// resolved with, so two trees with one shape resolve every path to
// corresponding nodes; and since the shape holds each element's attributes and
// text, rows that were reordered give another shape unless they are equal in
// all of that, in which case their order makes no difference. The children of
// a dj-update="ignore" element are the client's and are left out (#4283). The server
// computes the same value from its render (`dom_shape`,
// python/djust/_internal/render/render_digest.py); the page-POST fallback applies a patch
// answer, which is addressed by path, only while the DOM has the shape of the
// render the patches were computed from.
const _SHAPE_CRC = (() => {
    const table = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
        let c = n;
        for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
        table[n] = c >>> 0; // eslint-disable-line security/detect-object-injection
    }
    return table;
})();

// Attributes client code writes on a page that is still the server's render
// (presentation and widget state) are not part of the shape. Kept equal to
// `_SKIPPED_ATTRS` / `_SKIPPED_ATTR_PREFIXES` in _render_digest.py.
const _SHAPE_SKIPPED = new Set(('class style dj-id open hidden disabled checked selected tabindex role '
    + 'data-live-hydrated data-open data-visible data-position data-current '
    + 'data-theme data-theme-mode').split(' '));
const _SHAPE_SKIPPED_PREFIX = /^(aria-|data-djust-|data-dj-|data-upload-|data-stream-)/;
const _shapeText = (text: string) => text.replace(/[ \t\n\r\f]+/g, ' ').replace(/^ | $/g, '');

// #4001: the fallback computes the shape before every request and again before
// it applies the answer, and walking a 6,000-element page costs ~10 ms each
// time. So each element's piece of the text (its open tag, its children's
// pieces, '>') is hashed once and kept with its CRC-32, its Adler-32 sums and
// its length; a parent's piece combines its children's (zlib's crc32_combine
// and adler32_combine), which gives the value of hashing the whole text in one
// pass, byte for byte. A MutationObserver on the document forgets the pieces of
// every element a change is in or under, and of every element (re)inserted (a
// node changed while detached). The content of a <template> is not observed,
// so nothing in or around one is kept. Work follows the change, not the page.
const _SHAPE_POLY = 0xEDB88320;
const _SHAPE_BASE = 65521;

/** (a * b) mod the CRC-32 polynomial, reflected (zlib's multmodp). */
function _shapeMulMod(a: any, b: any) {
    let p = 0;
    for (let m = 0x80000000; m; m >>>= 1) {
        if (a & m) {
            p ^= b;
            if ((a & (m - 1)) === 0) break;
        }
        b = b & 1 ? (b >>> 1) ^ _SHAPE_POLY : b >>> 1;
    }
    return p >>> 0;
}

const _SHAPE_X2N = (() => {
    const table = new Uint32Array(32);
    let p = 0x40000000;
    table[0] = p;
    for (let n = 1; n < 32; n++) table[n] = p = _shapeMulMod(p, p); // eslint-disable-line security/detect-object-injection
    return table;
})();
const _shapeX8n = new Map();

/** x^(8 * len) mod the polynomial: what appending `len` bytes does to a CRC. */
function _shapeShift(len: number) {
    let p = _shapeX8n.get(len);
    if (p !== undefined) return p;
    p = 0x80000000;
    for (let n = len, k = 3; n; n = Math.floor(n / 2), k++) {
        if (n & 1) p = _shapeMulMod(_SHAPE_X2N[k & 31], p);
    }
    if (_shapeX8n.size > 4096) _shapeX8n.clear();
    _shapeX8n.set(len, p);
    return p;
}

/** A running hash of the shape text: bytes streamed in, kept pieces combined in. */
class _ShapeHash {
    declare crc: number;
    declare a: number;
    declare b: number;
    declare len: number;
    declare volatile: boolean;

    constructor() {
        this.crc = 0xFFFFFFFF; // the CRC register (pre-conditioned)
        this.a = 1;
        this.b = 0;
        this.len = 0;
        this.volatile = false; // holds a piece that cannot be kept
    }
    byte(code: number) {
        this.crc = _SHAPE_CRC[(this.crc ^ code) & 0xFF] ^ (this.crc >>> 8);
        this.a = (this.a + code) % _SHAPE_BASE;
        this.b = (this.b + this.a) % _SHAPE_BASE;
        this.len++;
    }
    /** The UTF-8 bytes of `text`. */
    put(text: string) {
        for (const char of text) {
            const c = char.codePointAt(0);
            if (c! < 0x80) this.byte(c!);
            else if (c! < 0x800) { this.byte(0xC0 | (c! >> 6)); this.byte(0x80 | (c! & 63)); }
            else if (c! < 0x10000) { this.byte(0xE0 | (c! >> 12)); this.byte(0x80 | ((c! >> 6) & 63)); this.byte(0x80 | (c! & 63)); }
            else { this.byte(0xF0 | (c! >> 18)); this.byte(0x80 | ((c! >> 12) & 63)); this.byte(0x80 | ((c! >> 6) & 63)); this.byte(0x80 | (c! & 63)); }
        }
    }
    /** Append a finished piece, as if its bytes were streamed in. */
    add(piece: any) {
        if (piece.volatile) this.volatile = true;
        if (!piece.len) return;
        const crc = (_shapeMulMod(_shapeShift(piece.len), (this.crc ^ 0xFFFFFFFF) >>> 0) ^ piece.crc) >>> 0;
        this.crc = (crc ^ 0xFFFFFFFF) >>> 0;
        const rem = piece.len % _SHAPE_BASE;
        let a = this.a + piece.a + _SHAPE_BASE - 1;
        let b = (rem * this.a) % _SHAPE_BASE + this.b + piece.b + _SHAPE_BASE - rem;
        if (a >= _SHAPE_BASE) a -= _SHAPE_BASE;
        if (a >= _SHAPE_BASE) a -= _SHAPE_BASE;
        if (b >= _SHAPE_BASE * 2) b -= _SHAPE_BASE * 2;
        if (b >= _SHAPE_BASE) b -= _SHAPE_BASE;
        this.a = a;
        this.b = b;
        this.len += piece.len;
    }
    piece() {
        return {crc: (this.crc ^ 0xFFFFFFFF) >>> 0, a: this.a, b: this.b, len: this.len, volatile: this.volatile};
    }
}

// The kept pieces, and the observer that forgets them. `var`: #1370.
var _shapePieces: any = null; // eslint-disable-line no-var
var _shapeObserver: MutationObserver | null = null; // eslint-disable-line no-var

function _shapeForget(records: MutationRecord[]) {
    for (const r of records) {
        for (let n: Node | null = r.target; n; n = n.parentNode) _shapePieces.delete(n);
        if (r.type === 'childList') {
            r.addedNodes.forEach((n: any) => {
                if (n.nodeType !== 1) return;
                _shapePieces.delete(n);
                n.querySelectorAll('*').forEach((el: HTMLElement) => _shapePieces.delete(el));
            });
        }
    }
}

/** True when pieces may be kept: the observer that forgets them is running. */
function _shapeWatch() {
    if (!_shapeObserver && typeof MutationObserver === 'function') {
        _shapePieces = new WeakMap();
        _shapeObserver = new MutationObserver(_shapeForget);
        _shapeObserver.observe(document,
            { subtree: true, childList: true, attributes: true, characterData: true });
    }
    if (!_shapeObserver) return false;
    _shapeForget(_shapeObserver.takeRecords());
    return true;
}

/** Append the pieces of `node`'s significant children to `hash`. */
function _shapeChildren(hash: any, node: Node, keep: boolean) {
    for (const child of (getSignificantChildren(node) as Iterable<any>)) {
        if (child.nodeType === Node.COMMENT_NODE) {
            hash.put('!');
        } else if (child.nodeType === Node.TEXT_NODE) {
            hash.put('"' + _shapeText(child.textContent) + '\0');
        } else {
            const pending = (child as HTMLElement).getAttribute && (child as HTMLElement).getAttribute('data-dj-optimistic-pending');
            if (pending === 'append' || pending === 'prepend') continue;
            hash.add(_shapePiece(child as HTMLElement, keep));
        }
    }
}

/** `el`'s piece: `<tag attrs`, its children (or its shown text), `>`. */
function _shapePiece(el: HTMLElement, keep: boolean) {
    if (keep) {
        const kept = _shapePieces.get(el);
        if (kept) return kept;
    }
    const hash = new _ShapeHash();
    // A template's content is another tree, which the observer does not see.
    if (el.tagName === 'TEMPLATE') hash.volatile = true;
    const csrf = el.getAttribute('name') === 'csrfmiddlewaretoken';
    const attrs = [];
    for (const name of el.getAttributeNames()) {
        const lower = name.toLowerCase();
        if (_SHAPE_SKIPPED.has(lower) || _SHAPE_SKIPPED_PREFIX.test(lower)) continue;
        // Django masks the CSRF token again on every render.
        if (csrf && lower === 'value') continue;
        attrs.push([lower, el.getAttribute(name)]);
    }
    // Sort names before adding '='. A prefix such as dj-hook sorts before
    // dj-hook-value-props on the server, but dj-hook= sorts after it.
    attrs.sort(([left], [right]) => left! < right! ? -1 : left! > right! ? 1 : 0);
    const pairs = attrs.map(([name, value]) => ' ' + name + '=' + value + '\0');
    hash.put('<' + el.tagName.toLowerCase() + pairs.join(''));
    // dj-disable-with shows other text while its request is out.
    const shown = el.getAttribute('data-djust-original-text');
    // A dj-update="ignore" subtree is the client's (#4283): not walked.
    if (el.getAttribute('dj-update') !== 'ignore') {
        if (shown === null) _shapeChildren(hash, el, keep && !hash.volatile);
        else if (shown === ' ' || /[^ \t\n\r\f]/.test(shown)) hash.put('"' + _shapeText(shown) + '\0');
    }
    hash.put('>');
    const piece = hash.piece();
    if (keep && !piece.volatile) _shapePieces.set(el, piece);
    return piece;
}

/** The shape of `root`'s tree as 16 hex digits, or null if it cannot be computed. */
export function domShape(root: Root) {
    if (!root) return null;
    const hash = new _ShapeHash();
    // The root's own children are walked every time: which of a <body> root's
    // children count depends on the page (isForeignBodyChild), not on them.
    _shapeChildren(hash, root, _shapeWatch() && (root as HTMLElement).tagName !== 'TEMPLATE');
    const {crc, a, b} = hash.piece();
    const hex = (n: any) => (n >>> 0).toString(16).padStart(8, '0');
    return hex(crc) + hex((b << 16) | a);
}
window.djust.domShape = domShape;
// Tests: forget every kept piece, so the next shape is computed from scratch.
window.djust._domShapeForgetAll = () => { if (_shapePieces) _shapePieces = new WeakMap(); };

const WHITESPACE_PRESERVING_TAGS = ['PRE', 'CODE', 'TEXTAREA', 'SCRIPT', 'STYLE'];

/**
 * Does `node` keep every text child, whitespace-only ones included?
 *
 * Mirrors `preserve_whitespace` in crates/djust_vdom/src/parser.rs
 * (`build_children`), which decides by the DIRECT parent's tag: text directly
 * inside pre/code/textarea/script/style is kept verbatim; text inside any
 * other element — even one nested in a <pre> — follows the ordinary rule
 * (#3012). Deciding by ancestors instead counted whitespace the server drops.
 */
function isWhitespacePreserving(node: HTMLElement) {
    return !!node && node.nodeType === Node.ELEMENT_NODE &&
        WHITESPACE_PRESERVING_TAGS.includes(node.tagName.toUpperCase());
}

// ============================================================================
// dj-if subtree patch helpers — Foundation 2 of #1358 (Iter 2)
// ----------------------------------------------------------------------------
// The server (Iter 1) emits `<!--dj-if id="if-<8hex>-N"-->...<!--/dj-if-->`
// boundary markers around `{% if %}` block contents. The differ (Iter 3)
// will emit `RemoveSubtree` / `InsertSubtree` patches when conditionals
// flip. The handlers below dispatch those patch types.
//
// Until Iter 3 lands, no live frame contains these patch types — so this
// is zero-observable-behavior. The handlers exist so the next milestone
// can wire the differ without a coordinated client+server release.
// ============================================================================

/**
 * Extract the `id="..."` value from a dj-if open-marker comment body.
 *
 * Mirrors the format emitted by Iter 1's parser: e.g.
 * `dj-if id="if-a3b1c2d4-0"`. Returns `null` if the comment doesn't
 * contain an id token (e.g. legacy bare `dj-if` placeholder, #295).
 *
 * @param {string} text — comment textContent (already trimmed, since
 *   the open marker family is matched via `isDjIfComment`).
 * @returns {string|null}
 */
export function _extractDjIfMarkerId(text: string): string|null {
    if (typeof text !== 'string') return null;
    // Match id="..."  (only the open marker carries it; the close is /dj-if).
    // Quoted only — server emits double-quotes per parser.rs.
    const match = /id="([^"]+)"/.exec(text);
    return match ? match[1] : null;
}

/**
 * Walk the DOM (or a scoped root) and find the open-marker comment node
 * whose embedded id matches `targetId`.
 *
 * Uses a TreeWalker filtered to comment nodes for cheap traversal.
 * Reuses `isDjIfComment` to ignore non-dj-if comments.
 *
 * Inside `_applyPatchBatch` the per-batch map answers instead of a scan
 * (#3014); Move/Remove expect the marker, so a miss is confirmed with the
 * full scan.
 *
 * @param {string} targetId — the id substring to match (e.g. `"if-abc-0"`).
 * @param {Node} [root=document.body] — scoping root for the search.
 * @returns {Comment|null}
 */
export function _findDjIfOpenMarker(targetId: string, root: Node): Comment|null {
    const scopeRoot = root || document.body;
    if (!scopeRoot) return null;
    const index = _djIfMarkerIndex;
    if (index && index.root === scopeRoot) {
        const hit = index.byId.get(targetId);
        // A marker a RemoveSubtree detached earlier in the batch is absent.
        if (hit && hit.isConnected && scopeRoot.contains(hit)) return hit;
    }
    const walker = document.createTreeWalker(scopeRoot, NodeFilter.SHOW_COMMENT, null);
    let n = walker.nextNode();
    while (n) {
        const text = n.textContent || '';
        if (isDjIfComment(text)) {
            const id = _extractDjIfMarkerId(text.trim());
            if (id === targetId) return n as Comment;
        }
        n = walker.nextNode();
    }
    return null;
}

/**
 * The per-batch dj-if marker map (#3014): `{root, byId}` while
 * `_applyPatchBatch` runs, else `null`.
 *
 * Every MoveSubtree / InsertSubtree / RemoveSubtree used to find its open
 * marker with a full-document TreeWalker scan, so a batch of N subtree ops cost
 * N scans (a 1,000-row `{% for %}{% if %}` prepend took ~2 s in jsdom). The
 * batch now scans once. The map stays correct through the batch because:
 * moves keep node identity; a removed marker is detached, which the lookup
 * checks (`isConnected` + inside the scope); and an InsertSubtree registers
 * the markers of the fragment it inserts (`_registerDjIfMarkers`).
 */
let _djIfMarkerIndex: any = null;

/** Add every dj-if open marker under `node` to `byId`; the first one per id wins. */
function _collectDjIfMarkers(node: Node, byId: any) {
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_COMMENT, null);
    let n = walker.nextNode();
    while (n) {
        const text = n.textContent || '';
        if (isDjIfComment(text)) {
            const id = _extractDjIfMarkerId(text.trim());
            if (id !== null) {
                const known = byId.get(id);
                if (!known || !known.isConnected) byId.set(id, n);
            }
        }
        n = walker.nextNode();
    }
}

/** Register the markers of a fragment about to be inserted, if a batch map is live. */
function _registerDjIfMarkers(fragment: any) {
    if (_djIfMarkerIndex && fragment) _collectDjIfMarkers(fragment, _djIfMarkerIndex.byId);
}

/**
 * Given an open-marker comment, find its matching close marker comment
 * by scanning forward through *sibling-order* DOM nodes and counting
 * `dj-if` opens / `/dj-if` closes.
 *
 * Handles nesting correctly: an inner open/close pair inside the
 * targeted subtree increments and decrements the depth counter without
 * ever returning to zero, so the outer close is the one returned.
 *
 * Uses a TreeWalker rooted at `document.body` (or the marker's
 * common ancestor if unconnected) and advances forward until depth
 * returns to 0.
 *
 * @param {Comment} openMarker — the matched open-marker comment node.
 * @returns {Comment|null} — the matching close marker, or null if
 *   none was found (malformed pairing — caller should warn + abort).
 */
export function _findDjIfCloseMarker(openMarker: Comment): Comment|null {
    if (!openMarker || !openMarker.parentNode) return null;
    // Walk only forward in document order — TreeWalker's currentNode
    // anchored at the open marker, then nextNode() until depth==0 on
    // a close.
    const root = openMarker.ownerDocument && openMarker.ownerDocument.body
        ? openMarker.ownerDocument.body
        : openMarker.parentNode;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_COMMENT, null);
    walker.currentNode = openMarker;
    let depth = 1;
    let n = walker.nextNode();
    while (n) {
        const trimmed = (n.textContent || '').trim();
        // Bare 'dj-if' is a legacy single-comment placeholder (#295) — it
        // does NOT participate in open/close pairing. Only the boundary
        // forms (`dj-if<space-or-tab>...` and `/dj-if`) bracket subtrees.
        if (trimmed === '/dj-if') {
            depth -= 1;
            if (depth === 0) return n as Comment;
        } else if (trimmed.startsWith('dj-if ') || trimmed.startsWith('dj-if\t')) {
            depth += 1;
        }
        n = walker.nextNode();
    }
    return null;
}

/**
 * Remove every node between (and including) the open and close marker
 * comments, in sibling order.
 *
 * The open and close are guaranteed to share the same parent, since the
 * Rust VDOM parser only emits boundary markers around `{% if %}` block
 * children inside a single parent context. Walks the open marker's
 * parent's children, collecting from `openMarker` through `closeMarker`
 * inclusive, and removes them.
 *
 * @param {Comment} openMarker
 * @param {Comment} closeMarker
 */
function _removeDjIfBracketedRange(openMarker: Comment, closeMarker: Comment) {
    const parent = openMarker.parentNode;
    if (!parent) return;
    const toRemove = [];
    let cursor: Node | null = openMarker;
    while (cursor) {
        toRemove.push(cursor);
        if (cursor === closeMarker) break;
        cursor = cursor.nextSibling;
    }
    for (const node of toRemove) {
        if (node.parentNode === parent) {
            teardownPollsIn(node);
            parent.removeChild(node);
        }
    }
}

/**
 * Apply a `RemoveSubtree` patch: locate the dj-if marker pair by id and
 * remove the bracketed range (markers + everything between).
 *
 * @param {Object} patch — `{type: 'RemoveSubtree', id: '...'}`.
 * @param {HTMLElement|null} rootEl — optional scoping root.
 * @returns {boolean} true on success, false if the marker wasn't found.
 */
export function applyRemoveSubtree(patch: Params, rootEl: HTMLElement|null = null): boolean {
    const targetId = String(patch.id || '');
    if (!targetId) {
        console.warn('[LiveView] RemoveSubtree patch missing id, skipping');
        return false;
    }
    const open = _findDjIfOpenMarker(targetId, rootEl as Node);
    if (!open) {
        // Idempotent no-op: the marker is already gone (likely removed by a
        // prior patch in the same batch, or an earlier patch cycle that
        // succeeded but the server's diff baseline hasn't caught up). The
        // desired end-state (no subtree with this id) is already achieved,
        // so treat as success rather than failure — returning false would
        // trigger the client's recovery-HTML fallback → page reload for a
        // scenario that's semantically fine. See #1370 rc8.
        if (globalThis.djustDebug) {
            console.log(
                '[LiveView] RemoveSubtree: marker already absent id=%s (idempotent no-op)',
                sanitizeIdForLog(targetId)
            );
        }
        return true;
    }
    const close = _findDjIfCloseMarker(open);
    if (!close) {
        console.warn('[LiveView] RemoveSubtree: close marker not found id=%s', sanitizeIdForLog(targetId));
        return false;
    }
    _removeDjIfBracketedRange(open, close);
    return true;
}

/**
 * The wrapper elements (outermost first) that put markup parsed in a
 * `<template>` where `parent`'s children are, so each element gets the
 * namespace a full page parse gives it; `null` when `parent`'s children are
 * parsed as HTML: an HTML parent, or an SVG `foreignObject` / `desc` /
 * `title` or a MathML `annotation-xml` with an HTML `encoding` (HTML
 * integration points). A MathML `mi` / `mo` / `mn` / `ms` / `mtext` (text
 * integration point) is a wrapper itself: its children are HTML, except
 * `mglyph` / `malignmark`.
 *
 * @param {Node|null} parent
 * @returns {string[]|null}
 */
function _foreignParseWrappers(parent: HTMLElement|null): string[]|null {
    if (!parent || parent.nodeType !== 1) return null;
    const name = parent.localName;
    if (parent.namespaceURI === SVG_NAMESPACE) {
        if (name === 'foreignObject' || name === 'desc' || name === 'title') return null;
        return ['svg'];
    }
    if (parent.namespaceURI === MATHML_NAMESPACE) {
        if (name === 'annotation-xml') {
            const encoding = String(parent.getAttribute('encoding') || '').toLowerCase();
            if (encoding === 'text/html' || encoding === 'application/xhtml+xml') return null;
            return ['math', 'annotation-xml'];
        }
        if (name === 'mi' || name === 'mo' || name === 'mn' || name === 'ms' || name === 'mtext') {
            return ['math', name];
        }
        return ['math'];
    }
    return null;
}

/**
 * Parse a server-emitted HTML fragment into a DocumentFragment using a
 * `<template>` element so any `<script>` tags inside are inert (not
 * executed). The fragment is the trust-boundary's responsibility — the
 * server is authoritative for HTML content; this just guarantees that
 * even if the server emits a script tag inadvertently, it doesn't run.
 *
 * The markup is parsed as children of `parent`, the element it is inserted
 * into: under an SVG or MathML parent it is parsed inside an `<svg>` /
 * `<math>` wrapper (see `_foreignParseWrappers`), so an element there is
 * SVG or MathML, as in the full render, not HTML. The server writes the
 * payload for exactly that parse. An HTML parent parses it as before.
 *
 * @param {string} html
 * @param {Node|null} [parent]
 * @returns {DocumentFragment}
 */
export function _parseSubtreeHtml(html: string, parent: Node|null): DocumentFragment {
    const tpl = document.createElement('template');
    const wrappers = _foreignParseWrappers(parent as HTMLElement | null);
    if (!wrappers) {
        tpl.innerHTML = String(html || '');
        return tpl.content;
    }
    const open = wrappers.map((name) => '<' + name + '>').join('');
    const close = wrappers.slice().reverse().map((name) => '</' + name + '>').join('');
    // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine; a template's content is inert
    tpl.innerHTML = open + String(html || '') + close;
    const content = tpl.content;
    const outer = content.firstChild;
    let context = outer;
    for (let depth = 1; depth < wrappers.length && context; depth++) {
        context = context.firstChild;
    }
    // Lift the parsed children out of the wrappers, in order, and drop the
    // (now empty) wrappers. The nodes stay in the template's inert document.
    if (context) {
        while (context.firstChild) content.insertBefore(context.firstChild, outer);
    }
    if (outer) content.removeChild(outer);
    return content;
}

/**
 * Parse a dj-root's inner HTML as the page parses the root's children, for
 * a morph of `root` (the prerendered mount morph): `innerHTML` on a detached
 * element of the live document, so with the page's scripting flag (a
 * `<noscript>` holds text). An SVG or MathML root parses it in an element of
 * its own namespace and name, so its children are SVG or MathML, as in the
 * full render, not HTML. An HTML root uses a `<div>`, as before.
 *
 * @param {string} html
 * @param {Element|null} root
 * @returns {Element} the element whose children are the root's new children
 */
export function _parseRootHtmlLive(html: string, root: Element|null): Element {
    let context;
    if (root && root.nodeType === 1 &&
        (root.namespaceURI === SVG_NAMESPACE || root.namespaceURI === MATHML_NAMESPACE)) {
        context = document.createElementNS(root.namespaceURI, root.localName);
        // An `annotation-xml` holds HTML or MathML by its `encoding`.
        if (root.hasAttribute('encoding')) context.setAttribute('encoding', root.getAttribute('encoding')!);
    } else {
        context = document.createElement('div');
    }
    // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine
    context.innerHTML = String(html || '');
    return context;
}

/**
 * `_parseRootHtmlLive`, made inert: the parse keeps the page's scripting
 * flag (a `<noscript>` holds text), but its elements belong to the live
 * document, so an `<img onerror>`, `<details open ontoggle>` or media
 * element in it would run its handler for the parse alone. The parsed tree
 * is copied into an inert document, and the live parse loses its handler
 * attributes before any event can reach it, so a handler runs once, for the
 * element the morph inserts.
 *
 * @param {string} html
 * @param {Element|null} root
 * @returns {Element} an inert copy of `_parseRootHtmlLive`'s element
 */
function _parseRootHtmlLiveInert(html: string, root: Element|null): Element {
    const live = _parseRootHtmlLive(html, root);
    const copy = document.implementation.createHTMLDocument('').importNode(live, true);
    for (const el of [live, ...live.querySelectorAll('*')]) {
        for (const attr of Array.from(el.attributes)) {
            if (attr.name.slice(0, 2).toLowerCase() === 'on') el.removeAttribute(attr.name);
        }
    }
    return copy;
}

/** Does `scope` hold an HTML `<noscript>` element? */
function _holdsHtmlNoscript(scope: Root) {
    for (const el of scope.querySelectorAll('noscript')) {
        if (el.namespaceURI === HTML_NAMESPACE) return true;
    }
    return false;
}

/**
 * Parse a full-HTML frame (`html_update`, `html_recovery`: the dj-root's
 * inner HTML) into the node whose children `root` is morphed against. The
 * parse is inert. An HTML root parses it with `DOMParser`, as before; an SVG
 * or MathML root parses it as its own children (`_parseSubtreeHtml`), so
 * they keep the root's namespace, as in the full render. A `[dj-root]`
 * element in the frame is used when present, as before.
 *
 * Both inert parses have scripting disabled, so they read the content of an
 * HTML `<noscript>` as markup, where the page (scripting enabled) has the
 * text the server wrote. A frame whose parse holds an HTML `<noscript>` is
 * therefore parsed again as the mount morph parses (`_parseRootHtmlLive`,
 * the page's scripting flag), so the `<noscript>` holds that text, and kept
 * inert (`_parseRootHtmlLiveInert`).
 *
 * @param {string} html
 * @param {Element} root
 * @returns {Node}
 */
export function _parseRootFrameHtml(html: string, root: Element): Node {
    let scope;
    let parsed;
    if (_foreignParseWrappers(root as HTMLElement)) {
        scope = _parseSubtreeHtml(html, root);
        parsed = scope.querySelector('[dj-root]') || scope;
    } else {
        // codeql[js/xss] -- html is server-rendered by the trusted Django/Rust template engine; DOMParser creates an inert document
        scope = new DOMParser().parseFromString(html, 'text/html');
        parsed = scope.querySelector('[dj-root]') || scope.body;
    }
    if (!_holdsHtmlNoscript(scope)) return parsed;
    const live = _parseRootHtmlLiveInert(html, root);
    return live.querySelector('[dj-root]') || live;
}

/**
 * True when `parent` itself holds the open marker `id`. Its children only: the
 * same id can still sit in another element that a later patch of this batch
 * replaces, and taking that one for this block would lose the content.
 */
function _holdsDjIfMarker(parent: HTMLElement, id: string) {
    // A fresh id, the common case, is not in the batch's map (#3014).
    if (!id || (_djIfMarkerIndex && !_djIfMarkerIndex.byId.has(String(id)))) return false;
    return Array.from(parent.childNodes).some((n) => n.nodeType === Node.COMMENT_NODE
        && isDjIfComment(n.textContent || '')
        && _extractDjIfMarkerId(n.textContent!.trim()) === String(id));
}

/**
 * Apply an `InsertSubtree` patch: parse the server-emitted HTML
 * fragment (which carries its own `<!--dj-if id="..."-->...
 * <!--/dj-if-->` marker pair + content) and insert at `parent` /
 * `index`.
 *
 * Uses Shape A (server emits the full marker pair). Patch shape:
 *   {type: 'InsertSubtree', id: '...', html: '...',
 *    path: [parent path], index: N, d: <parent dj-id?>}
 *
 * @param {Object} patch
 * @param {HTMLElement|null} rootEl — optional scoping root.
 * @returns {boolean}
 */
export function applyInsertSubtree(patch: Params, rootEl: HTMLElement|null = null): boolean {
    if (typeof patch.html !== 'string' || !patch.html) {
        console.warn('[LiveView] InsertSubtree patch missing html, skipping');
        return false;
    }
    // Resolve the parent node via the same path/d resolution other
    // child-ops use.
    const parent = getNodeByPath(patch.path!, patch.d, rootEl);
    if (!parent) {
        console.warn('[LiveView] InsertSubtree: parent not found path=%s id=%s',
            Array.isArray(patch.path) ? patch.path.map(Number).join('/') : 'invalid',
            sanitizeIdForLog(patch.id));
        return false;
    }
    if (parent.nodeType !== 1) {
        if (globalThis.djustDebug) {
            console.log('[LiveView] InsertSubtree: parent is non-element (nodeType=%d), skipping', parent.nodeType);
        }
        return false;
    }
    // Idempotent no-op: the parent already holds the marker with this id.
    // Inserting again would duplicate content. Skip. (Counterpart to the
    // idempotency check in applyRemoveSubtree; see #1370 rc8.)
    if (_holdsDjIfMarker(parent, patch.id)) {
        if (globalThis.djustDebug) {
            console.log(
                '[LiveView] InsertSubtree: marker already present id=%s (idempotent no-op)',
                sanitizeIdForLog(patch.id)
            );
        }
        return true;
    }
    const fragment = _parseSubtreeHtml(patch.html, parent);
    // #2058: scan BEFORE insertion — a DocumentFragment's children move out
    // of it (and it becomes empty) once inserted, so this is the only point
    // that can see what was in the fragment. A classic <script> inside an
    // InsertSubtree payload (e.g. a {% if %} block that toggled on) is
    // parsed via <template>.innerHTML (see _parseSubtreeHtml above) and is
    // therefore inert-by-spec exactly like #1848 — loud DEBUG-mode warning.
    _warnDeadScripts(fragment);
    _registerDjIfMarkers(fragment);
    // Determine insert position: index counted against significant
    // children (matches InsertChild semantics).
    const children = getSignificantChildren(parent);
    const refChild = (typeof patch.index === 'number' ? children[patch.index] : null) || null;
    if (refChild) {
        parent.insertBefore(fragment, refChild);
    } else {
        parent.appendChild(fragment);
    }
    return true;
}

/**
 * Whether children of `host` can be moved without leaving the document: with
 * `moveBefore()` an iframe is not reloaded, a video goes on, and focus, text
 * selection, scroll positions and running animations stay. It works only on
 * connected nodes.
 */
function _movesInPlace(host: HTMLElement) {
    return typeof host.moveBefore === 'function' && host.isConnected;
}

/** Put `node`, already somewhere on the page, before `ref` in `host`. */
function _moveNode(host: HTMLElement, node: Node, ref: any) {
    if (_movesInPlace(host) && node.isConnected) {
        try {
            host.moveBefore!(node, ref);
            return;
        } catch (_e) {
            // Another document or shadow tree: an ordinary move.
        }
    }
    host.insertBefore(node, ref);
}

/**
 * Apply a `MoveSubtree` patch: locate the dj-if marker pair by id, detach the
 * whole `<!--dj-if id="X"-->...<!--/dj-if-->` range, and re-insert it at
 * `index` among the parent's significant children (#1666).
 *
 * The "move" verb for boundary spans — the markers are id-less `#comment`
 * nodes, so a plain `MoveChild` can't target them. Unlike Remove+Insert, this
 * preserves the inner nodes' identity (and any state/focus tied to inner
 * dj-ids). Applied AFTER the path/index child ops so the surrounding siblings
 * are in their final positions and `index` resolves against the new-frame.
 *
 * Patch shape: `{type: 'MoveSubtree', id, path: [parent path], d: <parent
 * dj-id?>, index: N}`.
 *
 * @param {Object} patch
 * @param {HTMLElement|null} rootEl — optional scoping root.
 * @returns {boolean}
 */
export function applyMoveSubtree(patch: Params, rootEl: HTMLElement|null = null): boolean {
    const targetId = String(patch.id || '');
    if (!targetId) {
        console.warn('[LiveView] MoveSubtree patch missing id, skipping');
        return false;
    }
    const open = _findDjIfOpenMarker(targetId, rootEl as Node);
    if (!open) {
        // Marker absent — nothing to move. Idempotent no-op (a prior patch in
        // the batch may have torn it down); returning false would trigger the
        // recovery-HTML fallback for a semantically-fine state.
        if (globalThis.djustDebug) {
            console.log(
                '[LiveView] MoveSubtree: marker absent id=%s (idempotent no-op)',
                sanitizeIdForLog(targetId)
            );
        }
        return true;
    }
    const close = _findDjIfCloseMarker(open);
    if (!close) {
        console.warn('[LiveView] MoveSubtree: close marker not found id=%s', sanitizeIdForLog(targetId));
        return false;
    }
    const parent = getNodeByPath(patch.path!, patch.d, rootEl);
    if (!parent || parent.nodeType !== 1) {
        console.warn('[LiveView] MoveSubtree: parent not found path=%s id=%s',
            Array.isArray(patch.path) ? patch.path.map(Number).join('/') : 'invalid',
            sanitizeIdForLog(targetId));
        return false;
    }
    // Collect the marker range (open..close inclusive, sibling order).
    const range = [];
    let cursor: Node | null = open;
    while (cursor) {
        range.push(cursor);
        if (cursor === close) break;
        cursor = cursor.nextSibling;
    }
    // The target index is among the parent's significant children WITHOUT the
    // range.
    const moving = new Set(range);
    const children = getSignificantChildren(parent).filter((c) => !moving.has(c));
    const refChild = (typeof patch.index === 'number' ? children[patch.index] : null) || null;
    for (const node of range) _moveNode(parent, node, refChild);
    return true;
}

// Export for testing
window.djust._applyRemoveSubtree = applyRemoveSubtree;
window.djust._applyInsertSubtree = applyInsertSubtree;
window.djust._applyMoveSubtree = applyMoveSubtree;
window.djust._parseSubtreeHtml = _parseSubtreeHtml;
window.djust._parseRootHtmlLive = _parseRootHtmlLive;
window.djust._parseRootFrameHtml = _parseRootFrameHtml;
window.djust._findDjIfOpenMarker = _findDjIfOpenMarker;
window.djust._findDjIfCloseMarker = _findDjIfCloseMarker;
window.djust._extractDjIfMarkerId = _extractDjIfMarkerId;

// Export for testing
window.djust.getSignificantChildren = getSignificantChildren;
window.djust.isSignificantChild = isSignificantChild;
window.djust.isForeignBodyChild = isForeignBodyChild;
window.djust.replaceContainerHtml = replaceContainerHtml;
window.djust.markBodyStamped = markBodyStamped;
window.djust._applySinglePatch = applySinglePatch;
window.djust._stampDjIds = _stampDjIds;
window.djust._getNodeByPath = getNodeByPath;
window.djust._isDjIfComment = isDjIfComment;
window.djust.createNodeFromVNode = createNodeFromVNode;
window.djust.preserveFormValues = preserveFormValues;
window.djust.syncBroadcastTextareas = syncBroadcastTextareas;
window.djust.saveFocusState = saveFocusState;
window.djust.restoreFocusState = restoreFocusState;
window.djust.morphChildren = morphChildren;
window.djust.morphElement = morphElement;
window.djust._applyDjUpdateElements = applyDjUpdateElements; // for tests

/**
 * Group patches by their parent path for batching.
 *
 * Child operations (InsertChild, RemoveChild, MoveChild) use the full path
 * as the parent key because the path points to the parent container.
 * Node-targeting operations (SetAttribute, SetText, etc.) use slice(0,-1)
 * because the path points to the node itself, and the parent is one level up.
 */
const CHILD_OPS = new Set(['InsertChild', 'RemoveChild', 'MoveChild']);
export function groupPatchesByParent(patches: Patch[]) {
    const groups = new Map(); // Use Map to avoid prototype pollution
    for (const patch of patches) {
        const parentPath = CHILD_OPS.has(patch.type)
            ? patch.path!.join('/')
            : patch.path!.slice(0, -1).join('/');
        if (!groups.has(parentPath)) {
            groups.set(parentPath, []);
        }
        groups.get(parentPath).push(patch);
    }
    return groups;
}
window.djust._groupPatchesByParent = groupPatchesByParent;

/**
 * Group InsertChild patches with consecutive indices.
 * Only consecutive inserts can be batched with DocumentFragment.
 *
 * Example: [2, 3, 4, 7, 8] -> [[2,3,4], [7,8]]
 *
 * @param {Array} inserts - Array of InsertChild patches
 * @returns {Array<Array>} - Groups of consecutive inserts
 */
export function groupConsecutiveInserts(inserts: any[]): Array<any[]> {
    if (inserts.length === 0) return [];

    // Sort by index first
    inserts.sort((a, b) => a.index - b.index);

    const groups = [];
    let currentGroup = [inserts[0]];

    for (let i = 1; i < inserts.length; i++) {
        // Check if this insert is consecutive with the previous one AND targets same parent
        // eslint-disable-next-line security/detect-object-injection
        if (inserts[i].index === inserts[i - 1].index + 1 && inserts[i].d === inserts[i - 1].d) {
            // eslint-disable-next-line security/detect-object-injection
            currentGroup.push(inserts[i]);
        } else {
            // Start a new group
            groups.push(currentGroup);
            // eslint-disable-next-line security/detect-object-injection
            currentGroup = [inserts[i]];
        }
    }

    // Don't forget the last group
    groups.push(currentGroup);

    return groups;
}
window.djust._groupConsecutiveInserts = groupConsecutiveInserts;

/**
 * Sort patches into phases for correct DOM mutation sequencing.
 *
 * The id-based subtree patches (RemoveSubtree / InsertSubtree) MUST
 * run before the path/index-based child patches. The server emits
 * path-based RemoveChild/InsertChild indices that reflect the NEW
 * tree's positions — i.e., the positions AFTER the boundary-keyed
 * removals/insertions have been applied. Running RemoveChild first
 * (with a new-tree index) against the still-old DOM state would
 * either target the wrong child or fail path resolution entirely.
 *
 * This was the #1370 path-dependent corruption: short-path batches
 * (≤10 patches) skipped the id-first pre-pass that the long-path
 * did, so RemoveChild landed before RemoveSubtree and removed the
 * wrong child. The fix is to give id-based patches phases that sort
 * ahead of any path/index-based phase.
 *
 * Phases:
 *   -2: RemoveSubtree (tear down keyed subtrees first)
 *    0: RemoveChild (descending index within same parent)
 *    1: InsertChild + MoveChild — per parent, applied TOGETHER as placements
 *       at their final index
 *    3: MoveSubtree + InsertSubtree (boundary-span ops, INTERLEAVED by
 *       ascending target index — see below)
 *    4: SetText, SetAttribute, other node-targeting patches
 *
 * Boundary-span ordering (#1678): InsertSubtree was historically phase -1
 * (before path ops), but its `index` is a FINAL-structure index. When a tab
 * activates whose body is a NESTED conditional (e.g. `{% if ideas %}{% if
 * has_cards %}{% kanban %}{% else %}{% empty_state %}{% endif %}{% endif %}`),
 * the differ emits MoveSubtree(outer boundary) + InsertSubtree(inner boundary)
 * where the inner index assumes the outer is already at its final position.
 * Running InsertSubtree before MoveSubtree inserted the inner span as a
 * SIBLING of the outer boundary instead of NESTED inside it — the client's
 * flat marker tree then diverged from the server's by one significant child,
 * so a later positional `SetText` landed on a dj-if comment marker →
 * html_recovery (#1678). With flat indices there is no linear phase order that
 * satisfies #1370 (Insert-before-path), #1666 (Move-after-path) AND #1678
 * (Insert-after-Move) simultaneously. The break: keep the boundary-span ops
 * (Move + Insert) in a single phase AFTER the child ops (#1666), and apply
 * them in ASCENDING target-index order so each lower-index op builds the
 * correct prefix before a higher-index op resolves against it (the outer
 * boundary is repositioned before the nested insert lands inside it).
 *
 * NOTE (#2999): applyPatches no longer applies a batch op-by-op in this
 * order — see _applyPatchBatch, which places inserts, moves and dj-if spans
 * together by final index. This sort is kept for callers that apply single
 * patches themselves.
 */
export function _sortPatches(patches: Patch[]) {
    function patchPhase(p: any) {
        switch (p.type) {
            case 'RemoveSubtree': return -2;
            case 'RemoveChild':   return 0;
            case 'InsertChild':   return 1;
            case 'MoveChild':     return 1;
            case 'MoveSubtree':   return 3;
            case 'InsertSubtree': return 3;
            // The [dj-virtual] keyed ops MUST share one phase and MUST keep
            // their emitted order (#2017). `before_key` names an anchor that
            // an EARLIER op placed, so splitting them into natural
            // Remove/Move/Insert phases breaks the anchors — a Rust test
            // (virtual_keyed_ops_2017.rs::ops_are_only_correct_in_emitted_order)
            // pins that phase-sorting them diverges from the correct result.
            // Listed explicitly rather than falling through to `default` so
            // the requirement is visible at the place it could be broken;
            // Array#sort is stable (ES2019+), which is what preserves order
            // within the phase.
            case 'VirtualRemove':
            case 'VirtualMove':
            case 'VirtualInsert': return 4;
            default:              return 4;
        }
    }
    patches.sort(function(a, b) {
        const phaseA = patchPhase(a);
        const phaseB = patchPhase(b);
        if (phaseA !== phaseB) return phaseA - phaseB;
        // Within RemoveChild phase, sort by descending index per parent
        if (phaseA === 0) {
            const pA = JSON.stringify(a.path);
            const pB = JSON.stringify(b.path);
            if (pA === pB) return b.index - a.index;
        }
        // Within the placement phase, sort by ascending FINAL index per
        // parent (#2999): `index` for an insert, `to` for a move.
        if (phaseA === 1) {
            const pA = JSON.stringify(a.path);
            const pB = JSON.stringify(b.path);
            if (pA === pB) return _placementIndex(a) - _placementIndex(b);
        }
        // Within the boundary-span phase, apply by ASCENDING target index so a
        // moved outer boundary is positioned before a nested insert lands
        // inside it (#1678). Indices are parent-absolute significant-child
        // positions in the final tree.
        if (phaseA === 3) {
            const ai = typeof a.index === 'number' ? a.index : 0;
            const bi = typeof b.index === 'number' ? b.index : 0;
            return ai - bi;
        }
        return 0;
    });
    return patches;
}
window.djust._sortPatches = _sortPatches;

/** Final index of a placement op (#2999). */
function _placementIndex(patch: Patch) {
    return patch.type === 'MoveChild' ? patch.to : patch.index;
}

const _PLACEMENT_OPS = new Set(['InsertChild', 'MoveChild', 'InsertSubtree', 'MoveSubtree']);

/**
 * Remove `child` from `parent` the way a RemoveChild patch does: honour a
 * dj-remove deferral, and clear a textarea's value when its text goes.
 */
function _removeChildNode(parent: FormField, child: Node) {
    const wasTextNode = child.nodeType === Node.TEXT_NODE;
    if (!wasTextNode
        && child.nodeType === Node.ELEMENT_NODE
        && globalThis.djust
        && typeof globalThis.djust.maybeDeferRemoval === 'function'
        && globalThis.djust.maybeDeferRemoval(child as HTMLElement)) {
        return;
    }
    teardownPollsIn(child);
    childHost(parent).removeChild(child);
    if (wasTextNode && parent.tagName === 'TEXTAREA' && document.activeElement !== parent) {
        parent.value = '';
    }
}

/** The nodes of a dj-if span, open marker through close marker, or null. */
function _djIfSpanNodes(id: string, rootEl: HTMLElement | null) {
    const open = _findDjIfOpenMarker(String(id || ''), rootEl as Node);
    if (!open) return null;
    const close = _findDjIfCloseMarker(open);
    if (!close) return null;
    const nodes = [];
    for (let cur: Node | null = open; cur; cur = cur.nextSibling) {
        nodes.push(cur);
        if (cur === close) break;
    }
    return nodes;
}

/**
 * Apply one parent's placements — InsertChild, MoveChild, InsertSubtree,
 * MoveSubtree — each of which carries the FINAL index of what it places
 * (#2999). Every moved child and moved dj-if span is set aside first (an outer
 * span never carries a nested moved item with it: spans are claimed
 * innermost-first), then everything is placed by ascending final index. The
 * differ guarantees that what stays in place is already in final relative
 * order, so each placement at index `i` lands after exactly its `i` final
 * predecessors. Same model as patch.rs::apply_patches.
 */
function _placeChildren(parent: FormField, ops: any[], movedChildOf: any, rootEl: HTMLElement | null, tally: any) {
    const preserve = isWhitespacePreserving(parent);
    const isSig = (n: any) => isSignificantChild(n, preserve);
    // Where `parent`'s children live (a template's `.content`).
    const host = childHost(parent);

    // Claim the nodes each move carries: moved children first, then spans
    // from the smallest up.
    const owner = new Map();
    for (const op of ops) {
        if (op.type !== 'MoveChild') continue;
        const child = movedChildOf.get(op);
        if (child && child.parentNode === host && !owner.has(child)) owner.set(child, op);
    }
    const spans = [];
    for (const op of ops) {
        if (op.type !== 'MoveSubtree') continue;
        const nodes = _djIfSpanNodes(op.id, rootEl);
        if (nodes && nodes[0].parentNode === host) spans.push({ op, nodes });
    }
    spans.sort((a, b) => a.nodes.length - b.nodes.length);
    for (const { op, nodes } of spans) {
        for (const n of nodes) if (!owner.has(n)) owner.set(n, op);
    }
    // Set aside: out of the document, or, where the browser can move a node in
    // place, only out of `sig`. Then a node still waiting for its turn sits
    // between the others, which no placement looks at.
    const inPlace = _movesInPlace(host);
    const carried = new Map();
    for (const n of Array.from(host.childNodes)) {
        const op = owner.get(n);
        if (!op) continue;
        if (!carried.has(op)) carried.set(op, []);
        carried.get(op).push(n);
        if (!inPlace) host.removeChild(n);
    }

    const sig = Array.from(host.childNodes).filter((n) => isSig(n) && !owner.has(n));
    const sorted = ops.slice().sort((a: any, b: any) => _placementIndex(a) - _placementIndex(b));
    for (const op of sorted) {
        let nodes;
        if (op.type === 'InsertChild') {
            const created = createNodeFromVNode(op.node, parent);
            // <select> only accepts <option>/<optgroup>: keep the redirect the
            // single-patch path applies (inserts the node as a sibling).
            if (parent.tagName === 'SELECT' && !(created.nodeType === Node.ELEMENT_NODE &&
                    (created.tagName === 'OPTION' || created.tagName === 'OPTGROUP'))) {
                tally(applySinglePatch(op, rootEl), op);
                continue;
            }
            // A created subtree can carry dj-if markers; register them so a
            // later InsertSubtree's "already present?" probe sees them (#3014).
            _registerDjIfMarkers(created);
            nodes = [created];
        } else if (op.type === 'InsertSubtree') {
            if (_holdsDjIfMarker(parent, op.id)) {
                tally(true, op); // idempotent: already present
                continue;
            }
            if (typeof op.html !== 'string' || !op.html) {
                tally(false, op);
                continue;
            }
            const fragment = _parseSubtreeHtml(op.html, parent);
            _warnDeadScripts(fragment);
            _registerDjIfMarkers(fragment);
            nodes = Array.from(fragment.childNodes);
        } else {
            nodes = carried.get(op) || [];
            if (nodes.length === 0) {
                // A MoveSubtree whose marker is gone is an idempotent no-op; a
                // MoveChild whose child is gone failed.
                tally(op.type === 'MoveSubtree', op);
                continue;
            }
        }
        const at = Math.min(_placementIndex(op), sig.length);
        // eslint-disable-next-line security/detect-object-injection -- `at` is a clamped integer index
        const ref = sig[at] || null;
        if (inPlace && carried.has(op)) {
            for (const n of nodes) _moveNode(host, n, ref);
        } else {
            const frag = document.createDocumentFragment();
            for (const n of nodes) frag.appendChild(n);
            host.insertBefore(frag, ref);
        }
        sig.splice(at, 0, ...nodes.filter(isSig));
        if (op.type === 'InsertChild' && nodes[0].nodeType === Node.TEXT_NODE &&
                parent.tagName === 'TEXTAREA' && document.activeElement !== parent) {
            parent.value = String(nodes[0].textContent || '');
        }
        tally(true, op);
    }
}

/**
 * Apply a patch batch (#2999). The model (patch.rs::apply_patches is the
 * reference; the Rust round-trip tests check it against the differ):
 *
 *   1. Resolve every RemoveChild (by child_d, else its OLD index) and every
 *      MoveChild's child against the DOM as it is BEFORE the batch — indices
 *      in those ops are old-tree indices. Resolving an id-less RemoveChild
 *      after a RemoveSubtree had shifted the list removed the wrong node.
 *   2. RemoveSubtree (by marker id), then the resolved removals.
 *   3. Per parent, all placements together (_placeChildren). Inserts used to
 *      run before MoveSubtree/InsertSubtree, so their final indices resolved
 *      against a list whose boundaries were not in place yet.
 *   4. Everything else (SetText, SetAttr, Replace, virtual-list ops, …) in
 *      emitted order, addressed by final-tree path / dj-id.
 *
 * @returns {{ok: number, failed: number, failedIndices: number[]}}
 */
export function _applyPatchBatch(patches: Patch[], rootEl: HTMLElement | null): { ok: number; failed: number; failedIndices: number[]; } {
    // One dj-if marker map for the batch when it has subtree ops (#3014).
    const needsIndex = patches.some((p) => p && (p.type === 'MoveSubtree' ||
        p.type === 'InsertSubtree' || p.type === 'RemoveSubtree'));
    const scopeRoot = rootEl || document.body;
    if (!needsIndex || !scopeRoot || _djIfMarkerIndex) {
        return _applyPatchBatchInner(patches, rootEl);
    }
    const byId = new Map();
    _collectDjIfMarkers(scopeRoot, byId);
    _djIfMarkerIndex = { root: scopeRoot, byId };
    try {
        return _applyPatchBatchInner(patches, rootEl);
    } finally {
        _djIfMarkerIndex = null;
    }
}

function _applyPatchBatchInner(patches: Patch[], rootEl: HTMLElement | null) {
    let ok = 0;
    let failed = 0;
    const failedIndices: number[] = [];
    const indexOf = new Map(patches.map((p, i: number) => [p, i]));
    const tally = (success: boolean, p: any) => {
        if (success) { ok++; return; }
        failed++;
        if (indexOf.has(p)) failedIndices.push(indexOf.get(p)!);
    };

    const removeSubtrees = [];
    const removes = [];
    const placements = [];
    const rest = [];
    for (const p of patches) {
        if (!p) continue;
        if (p.type === 'RemoveSubtree') removeSubtrees.push(p);
        else if (p.type === 'RemoveChild') removes.push(p);
        else if (_PLACEMENT_OPS.has(p.type)) placements.push(p);
        else rest.push(p);
    }

    // 1. Resolve against the pre-batch DOM.
    const sigCache = new Map();
    const sigOf = (parent: HTMLElement) => {
        if (!sigCache.has(parent)) sigCache.set(parent, getSignificantChildren(parent));
        return sigCache.get(parent);
    };
    const childOf = (parent: HTMLElement, childD: string, index: number) => {
        if (childD) {
            const byId = _childByDjId(parent, childHost(parent), String(childD));
            if (byId) return byId;
        }
        // eslint-disable-next-line security/detect-object-injection -- server-provided integer index
        return (typeof index === 'number' && sigOf(parent)[index]) || null;
    };
    const toRemove = [];
    for (const p of removes) {
        const parent = getNodeByPath(p.path!, p.d, rootEl);
        if (!parent || parent.nodeType !== Node.ELEMENT_NODE) {
            tally(false, p);
            continue;
        }
        // A child that is already gone is an idempotent success, as before.
        const child = childOf(parent, p.child_d, p.index);
        if (child) toRemove.push([parent, child]);
        tally(true, p);
    }
    const movedChildOf = new Map();
    for (const p of placements) {
        if (p.type !== 'MoveChild') continue;
        const parent = getNodeByPath(p.path!, p.d, rootEl);
        if (parent && parent.nodeType === Node.ELEMENT_NODE) {
            movedChildOf.set(p, childOf(parent, p.child_d, p.from));
        }
    }

    // 2. Removals.
    for (const p of removeSubtrees) tally(applyRemoveSubtree(p, rootEl), p);
    for (const [parent, child] of toRemove) {
        if (child.parentNode === childHost(parent)) _removeChildNode(parent, child);
    }

    // 3. Placements, per parent in first-seen order.
    const groups = new Map();
    for (const p of placements) {
        const parent = getNodeByPath(p.path!, p.d, rootEl);
        if (!parent || parent.nodeType !== Node.ELEMENT_NODE) {
            console.warn('[LiveView] %s: parent not found path=%s', String(p.type).slice(0, 20),
                Array.isArray(p.path) ? p.path.map(Number).join('/') : 'invalid');
            tally(false, p);
            continue;
        }
        if (!groups.has(parent)) groups.set(parent, []);
        groups.get(parent).push(p);
    }
    for (const [parent, ops] of groups) {
        try {
            _placeChildren(parent, ops, movedChildOf, rootEl, tally);
        } catch (error: any) {
            console.error('[LiveView] Error placing children:', error.message || error);
            tally(false, ops[0]);
        }
    }

    // 4. Node patches, emitted order.
    for (const p of rest) tally(applySinglePatch(p, rootEl), p);
    failedIndices.sort((x, y) => x - y);
    return { ok, failed, failedIndices };
}
window.djust._applyPatchBatch = _applyPatchBatch;

/**
 * Apply a single patch operation.
 *
 * Patches include:
 * - `path`: Index-based path (fallback)
 * - `d`: Compact djust ID for O(1) querySelector lookup
 */
export function applySinglePatch(patch: Patch, rootEl: any = null) {
    // dj-if subtree patches (Foundation 2 of #1358) are dispatched by
    // marker id, not by path/d resolution. Short-circuit before the
    // generic `getNodeByPath` call so the dispatcher doesn't try to
    // resolve a non-applicable path.
    if (patch && (patch.type === 'RemoveSubtree' || patch.type === 'InsertSubtree' || patch.type === 'MoveSubtree')) {
        try {
            if (patch.type === 'RemoveSubtree') {
                return applyRemoveSubtree(patch, rootEl);
            }
            if (patch.type === 'MoveSubtree') {
                return applyMoveSubtree(patch, rootEl);
            }
            return applyInsertSubtree(patch, rootEl);
        } catch (error: any) {
            console.error('[LiveView] Error applying subtree patch:', error.message || error);
            return false;
        }
    }
    // Use ID-based resolution (d field) with path as fallback.
    // rootEl is threaded in by the scoped applier (Sticky LiveViews
    // Phase B) so child / sticky patches don't resolve against the
    // parent view's dj-id namespace.
    const node = (patch.type === 'SetText' && _textNodeByParent(patch, rootEl))
        || getNodeByPath(patch.path!, patch.d, rootEl);
    // A hidden {% dj_activity %} panel is patched like any other element: the
    // patch may be the one that shows it, and the server does not send again
    // what was skipped. Only what the render changed is touched, so typed
    // values and scroll offsets stay.
    if (!node) {
        // Sanitize for logging (patches come from trusted server, but log defensively)
        const safePath = Array.isArray(patch.path) ? patch.path.map(Number).join('/') : 'invalid';
        const patchType = String(patch.type || 'Unknown');
        console.warn('[LiveView] Patch failed (%s): node not found at path=%s, dj-id=%s', patchType, safePath, sanitizeIdForLog(patch.d));

        // A [dj-virtual] list holds off-window items DETACHED, so a patch
        // aimed at one legitimately resolves to null. Say so when we can
        // PROVE it — the generic causes below (third-party JS, a changed
        // {% if %}) are all wrong in that case, and following them is what
        // made #1988/#1989 expensive to investigate (#2017).
        //
        // Unconditional rather than djustDebug-gated because the helper only
        // answers when it positively identifies a detached holder: there is no
        // speculative branch to add noise. Runtime lookup — 29-virtual-list.ts
        // loads after this module.
        // Throttled: the lookup walks state.items, which is large by
        // definition on a virtual list, and the miss path can fire once per
        // patch in a batch. Unthrottled that is O(misses x items) on a page
        // already under strain — measured ~3ms per miss at 10k items. One
        // diagnosis per window is enough to point the reader at the cause.
        const nowMs = (globalThis.performance && globalThis.performance.now)
            ? globalThis.performance.now()
            : 0;
        if (
            nowMs - _lastVirtualDiagnosisAt > VIRTUAL_DIAGNOSIS_THROTTLE_MS &&
            globalThis.djust &&
            typeof globalThis.djust._findVirtualListHolding === 'function'
        ) {
            // Stamp BEFORE the lookup, not on a hit: the expensive case is a
            // MISS on a page that merely has a big list (full scan, no early
            // exit), and that is also the common case. Recording only on a hit
            // would leave every not-found miss paying the full cost.
            _lastVirtualDiagnosisAt = nowMs;
            // Scope to the SAME root the patch resolved against — dj-id
            // namespaces are per-view, so a document-wide scan would blame a
            // sticky child's list for a parent-root miss.
            const holder = globalThis.djust._findVirtualListHolding(patch.d!, rootEl);
            if (holder) {
                console.warn(
                    '[LiveView] ...the target is an off-window item held by a dj-virtual list ' +
                        '(container id=%s, dj-virtual=%s). It is detached by design, so this patch ' +
                        'cannot land until the item scrolls back into the window. Deeper reconcile ' +
                        'is tracked in #2017.',
                    sanitizeIdForLog(holder.id || '(no id)'),
                    // Not sanitizeIdForLog: it strips dots, so a context var
                    // like "chat.rows" would print as "chatrows" — mangling
                    // the very name this message exists to report.
                    sanitizeNameForLog(holder.getAttribute('dj-virtual') || '')
                );
            }
        }
        if (window.DEBUG_MODE) {
            console.groupCollapsed('[LiveView] Patch detail (%s)', patchType);
            if (globalThis.djustDebug) console.log('[LiveView] Full patch object:', JSON.stringify(patch));
            if (globalThis.djustDebug) console.log('[LiveView] Suggested causes:\n  - The DOM may have been modified by third-party JS\n  - A template {% if %} block may have changed the node count\n  - A conditional rendering path produced a different DOM structure');
            console.groupEnd();
        }
        return false;
    }

    try {
        switch (patch.type) {
            case 'Replace':
                // Stop the polls of the replaced subtree (prevents orphaned intervals)
                teardownPollsIn(node);
                const newNode = createNodeFromVNode(patch.node, node.parentNode);
                if (node.nodeType === Node.ELEMENT_NODE
                    && globalThis.djust
                    && typeof globalThis.djust.maybeDeferRemoval === 'function'
                    && node.hasAttribute('dj-remove')) {
                    // If a removal is already pending for this element, the
                    // replacement node was inserted by the prior patch — skip
                    // to avoid duplicates.
                    const alreadyPending = globalThis.djust.djRemove
                        && globalThis.djust.djRemove._pendingRemovals
                        && globalThis.djust.djRemove._pendingRemovals.has(node);
                    if (alreadyPending) {
                        break;
                    }
                    node.parentNode.insertBefore(newNode, node);
                    if (globalThis.djust.maybeDeferRemoval(node as HTMLElement)) {
                        break;
                    }
                    // Declined — drop the pre-inserted duplicate and fall
                    // through to the normal replace path.
                    node.parentNode.removeChild(newNode);
                }
                node.parentNode.replaceChild(newNode, node);
                break;

            case 'SetText': {
                const safeText = String(patch.text);
                node.textContent = safeText;
                // If this is a text node inside a textarea, also update the textarea's .value
                // (textContent alone doesn't update what's displayed in the textarea)
                if (node.parentNode && node.parentNode.tagName === 'TEXTAREA') {
                    if (document.activeElement !== node.parentNode) {
                        node.parentNode.value = safeText;
                    }
                }
                break;
            }

            case 'SetAttr': {
                // Guard: element-only methods (setAttribute) don't exist on text/comment nodes (#622)
                if (node.nodeType !== 1) {
                    if (globalThis.djustDebug) console.log('[LiveView] Patch %s targets non-element (nodeType=%d), skipping', patch.type, node.nodeType);
                    return false;
                }
                // Sanitize key to prevent prototype pollution
                const attrKey = String(patch.key);
                if (UNSAFE_KEYS.includes(attrKey)) break;
                const attrVal = String(patch.value != null ? patch.value : '');
                if (window.djust._localBindings?.capture(node, attrKey, attrVal)) break;
                // dj-ignore-attrs: element opts out of server updates for this key
                // (e.g. <dialog dj-ignore-attrs="open">).
                if (globalThis.djust && typeof globalThis.djust.isIgnoredAttr === 'function' &&
                    globalThis.djust.isIgnoredAttr(node, attrKey)) {
                    if (globalThis.djustDebug) {
                        console.debug('[LiveView] Skipped SetAttr on ignored attr %s', attrKey);
                    }
                    break;
                }
                if (attrKey === 'value' && (node.tagName === 'INPUT' || node.tagName === 'TEXTAREA')) {
                    if (document.activeElement !== node) {
                        node.value = attrVal;
                    }
                    node.setAttribute(attrKey, attrVal);
                } else if (attrKey === 'name' && (node.tagName === 'INPUT' || node.tagName === 'TEXTAREA' || node.tagName === 'SELECT')) {
                    // Input name changed = different field. Clear the value
                    // so the old field's content doesn't leak into the new field.
                    node.setAttribute(attrKey, attrVal);
                    const serverValue = node.getAttribute('value') || '';
                    node.value = serverValue;
                } else if (attrKey === 'checked' && node.tagName === 'INPUT') {
                    node.checked = true;
                    node.setAttribute('checked', '');
                } else if (attrKey === 'selected' && node.tagName === 'OPTION') {
                    node.selected = true;
                    node.setAttribute('selected', '');
                } else {
                    node.setAttribute(attrKey, attrVal);
                }
                break;
            }

            case 'RemoveAttr': {
                // Guard: element-only methods (removeAttribute) don't exist on text/comment nodes (#622)
                if (node.nodeType !== 1) {
                    if (globalThis.djustDebug) console.log('[LiveView] Patch %s targets non-element (nodeType=%d), skipping', patch.type, node.nodeType);
                    return false;
                }
                const removeKey = String(patch.key);
                // Never remove dj-* event handler attributes — defense in depth
                // against VDOM path mismatches from conditional rendering.
                // Also preserve data-dj-src (template source mapping).
                if (removeKey.startsWith('dj-') || removeKey === 'data-dj-src') {
                    break;
                }
                if (UNSAFE_KEYS.includes(removeKey)) break;
                if (window.djust._localBindings?.capture(node, removeKey, null)) break;
                if (removeKey === 'checked' && node.tagName === 'INPUT') {
                    node.checked = false;
                } else if (removeKey === 'selected' && node.tagName === 'OPTION') {
                    node.selected = false;
                }
                node.removeAttribute(removeKey);
                break;
            }

            case 'InsertChild': {
                // Guard: element-only methods (querySelector, tagName) don't exist on text/comment nodes (#622)
                if (node.nodeType !== 1) {
                    if (globalThis.djustDebug) console.log('[LiveView] Patch %s targets non-element (nodeType=%d), skipping', patch.type, node.nodeType);
                    return false;
                }
                const newChild = createNodeFromVNode(patch.node, node);
                // Guard: <select> only accepts <option>/<optgroup> as direct children.
                // When an adjacent {% if %} block expands, the server may resolve the
                // parent path to the <select> element rather than the surrounding
                // container, causing new sibling nodes to be inserted inside the
                // <select>.  Detect this mismatch and redirect the insert to the
                // correct parent so the new node becomes a sibling of <select>.
                const host = childHost(node);
                let insertTarget = host;
                let insertRefChild = null;
                const isSelectNode = node.nodeType === Node.ELEMENT_NODE && node.tagName === 'SELECT';
                const newChildIsOption = newChild.nodeType === Node.ELEMENT_NODE &&
                    (newChild.tagName === 'OPTION' || newChild.tagName === 'OPTGROUP');
                if (isSelectNode && !newChildIsOption) {
                    // Redirect: insert as sibling of <select> instead of inside it
                    insertTarget = node.parentNode;
                    insertRefChild = node.nextSibling;
                    if (globalThis.djustDebug) {
                        djLog('[LiveView] InsertChild redirected: non-option child into SELECT parent');
                    }
                } else {
                    if (patch.ref_d) {
                        // ID-based resolution: find sibling by dj-id (resilient to index shifts)
                        insertRefChild = _childByDjId(node, host, String(patch.ref_d));
                    }
                    if (!insertRefChild) {
                        // Fallback: index-based
                        const children = getSignificantChildren(node);
                        insertRefChild = children[patch.index] || null;
                    }
                }
                if (insertRefChild) {
                    insertTarget.insertBefore(newChild, insertRefChild);
                } else {
                    insertTarget.appendChild(newChild);
                }
                // If inserting a text node into a textarea, also update its .value
                if (newChild.nodeType === Node.TEXT_NODE && node.tagName === 'TEXTAREA') {
                    if (document.activeElement !== node) {
                        node.value = String(newChild.textContent || '');
                    }
                }
                break;
            }

            case 'RemoveChild': {
                // Guard: element-only methods (querySelector, tagName) don't exist on text/comment nodes (#622)
                if (node.nodeType !== 1) {
                    if (globalThis.djustDebug) console.log('[LiveView] Patch %s targets non-element (nodeType=%d), skipping', patch.type, node.nodeType);
                    return false;
                }
                const host = childHost(node);
                let child: any = null;
                if (patch.child_d) {
                    // ID-based resolution: find child by dj-id (resilient to index shifts)
                    child = _childByDjId(node, host, String(patch.child_d));
                }
                if (!child) {
                    // Fallback: index-based
                    const children = getSignificantChildren(node);
                    child = children[patch.index] || null;
                }
                if (child) {
                    const wasTextNode = child.nodeType === Node.TEXT_NODE;
                    const parentTag = node.tagName;
                    if (!wasTextNode
                        && child.nodeType === Node.ELEMENT_NODE
                        && globalThis.djust
                        && typeof globalThis.djust.maybeDeferRemoval === 'function'
                        && globalThis.djust.maybeDeferRemoval(child as HTMLElement)) {
                        break;
                    }
                    teardownPollsIn(child);
                    host.removeChild(child);
                    // If removing a text node from a textarea, also clear its .value
                    // (removing textContent alone doesn't update what's displayed)
                    if (wasTextNode && parentTag === 'TEXTAREA' && document.activeElement !== node) {
                        node.value = '';
                    }
                }
                break;
            }

            case 'MoveChild': {
                // Guard: element-only methods (querySelector) don't exist on text/comment nodes (#622)
                if (node.nodeType !== 1) {
                    if (globalThis.djustDebug) console.log('[LiveView] Patch %s targets non-element (nodeType=%d), skipping', patch.type, node.nodeType);
                    return false;
                }
                const host = childHost(node);
                let child;
                if (patch.child_d) {
                    // ID-based resolution: find direct child by dj-id (resilient to index shifts)
                    child = _childByDjId(node, host, String(patch.child_d));
                }
                if (!child) {
                    // Fallback: index-based
                    const fallbackChildren = getSignificantChildren(node);
                    child = fallbackChildren[patch.from];
                }
                if (child) {
                    // #2999: `to` is the index among the siblings WITHOUT the
                    // child (patch.rs::apply_patches).
                    const children = getSignificantChildren(node).filter((c) => c !== child);
                    _moveNode(host, child, children[patch.to] || null);
                }
                break;
            }

            case 'VirtualUpdate': {
                // #2136. Content for a surviving row, addressed by KEY with
                // the inner paths relative to the row itself — so an
                // off-window row (detached, held only in the pool) still gets
                // its update. Path-addressed content could not: the item index
                // counts ITEMS while the DOM holds only the visible window,
                // and the patches carry no dj-id, so they resolved positionally
                // and silently rewrote a different row after a scroll.
                if (node.nodeType !== 1) {
                    if (globalThis.djustDebug) console.log('[LiveView] Patch %s targets non-element (nodeType=%d), skipping', String(patch.type).slice(0, 50), node.nodeType);
                    return false;
                }
                if (typeof window.djust._virtualNodeForKey !== 'function') {
                    console.warn('[LiveView] VirtualUpdate received but the virtual-list module is absent');
                    return false;
                }
                const row = window.djust._virtualNodeForKey(node, patch.key);
                if (!row) {
                    console.warn('[LiveView] VirtualUpdate: no pool row for key %s', String(patch.key).slice(0, 80));
                    return false;
                }
                let allOk = true;
                let target = row;
                for (const inner of patch.patches || []) {
                    // A Replace at path [] targets the ROW ITSELF, which cannot
                    // be applied by mutating it — the generic arm reaches for
                    // `node.parentNode`, which is null off-window (throws) and
                    // is the SHELL in-window (succeeds, but leaves the pool
                    // holding the old node, so the change reverts on the next
                    // scroll — silently, with applyPatches returning true).
                    // Swap the pool entry instead, which is what the Rust
                    // simulator has always done for this op.
                    if (inner.type === 'Replace' && (!inner.path || inner.path.length === 0)) {
                        const replacement = createNodeFromVNode(inner.node, node);
                        if (!replacement || replacement.nodeType !== 1) {
                            console.warn('[LiveView] VirtualUpdate: could not build the replacement row for key %s', String(patch.key).slice(0, 80));
                            allOk = false;
                            continue;
                        }
                        if (!window.djust._virtualReplaceByKey(node, patch.key, replacement)) {
                            console.warn('[LiveView] VirtualUpdate: could not replace the pool row for key %s', String(patch.key).slice(0, 80));
                            allOk = false;
                            continue;
                        }
                        // Later inner patches apply to the NEW row.
                        target = replacement;
                        continue;
                    }
                    // The row is the ROOT for these — `path: []` IS the row.
                    if (!applySinglePatch(inner, target)) {
                        allOk = false;
                    }
                }
                // Deliberately does NOT mark the list dirty — EXCEPT via the
                // root-Replace branch above, which swaps node IDENTITY and so
                // must re-render (an in-window row would otherwise never
                // appear). Do not harmonize the two: they differ because
                // mutating a node and replacing it are different operations.
                //
                // For the mutating path: an inner patch
                // mutates the row NODE, so an attached row already shows the
                // change and no re-render is needed; an off-window row is
                // re-read from the pool when it scrolls back. In
                // variable-height mode a height change is already picked up by
                // the ResizeObserver (29-virtual-list.ts:214, `state.offsets =
                // null`; :409 is the NO-ResizeObserver fallback, not the RO). I could not construct a case where marking dirty
                // here changed any observable outcome — two attempts, both
                // gate-off-verified at 0 failures — so rather than ship an
                // unpinned line, it is gone. If a real case turns up, add the
                // mark AND the test together.
                //
                // One of those attempts argued JSDOM cannot discriminate,
                // because it does no layout so measured heights are all 0.
                // That is FALSE as a general claim — a driven ResizeObserver
                // stub discriminates cleanly (#1830), and is exactly how the
                // root-Replace branch's re-render got pinned. No such case
                // exists for THIS branch, but "JSDOM can't" was the wrong
                // reason to believe it.
                if (!allOk) return false;
                break;
            }

            case 'VirtualInsert':
            case 'VirtualMove':
            case 'VirtualRemove': {
                // ADR-026 iteration 2 (#2017 items 2 and 4). A [dj-virtual]
                // container's children are only the visible WINDOW, so the
                // differ addresses its rows by KEY instead of index; the full
                // collection lives in the list's item pool, which is where
                // these have to land.
                if (node.nodeType !== 1) {
                    if (globalThis.djustDebug) console.log('[LiveView] Patch %s targets non-element (nodeType=%d), skipping', String(patch.type).slice(0, 50), node.nodeType);
                    return false;
                }
                if (typeof window.djust._virtualKeyedOp !== 'function') {
                    console.warn('[LiveView] %s received but the virtual-list module is absent', String(patch.type).slice(0, 50));
                    return false;
                }
                // The node is passed alongside the patch rather than stamped
                // ONTO it: whoever holds the patch array would then pin a
                // detached DOM subtree.
                let insertNode = null;
                if (patch.type === 'VirtualInsert') {
                    // Materialise the row here rather than in the pool module:
                    // creating nodes is the patcher's job, and the pool stores
                    // nodes, not descriptors.
                    const created = createNodeFromVNode(patch.node, node);
                    // nodeType, not just truthiness: the pool's renderer sets
                    // `.style.height` on every item, so a text or comment node
                    // makes it throw — and that throw escapes the `finally`
                    // below, so applyPatches REJECTS instead of returning
                    // false, and DIRTY is never cleared, stranding every other
                    // list in the batch. Unreachable from the server today
                    // (the differ refuses unkeyed children), so this is
                    // defence in depth.
                    if (!created || created.nodeType !== 1) {
                        console.warn('[LiveView] VirtualInsert could not build an element for key %s', String(patch.key).slice(0, 80));
                        return false;
                    }
                    insertNode = created;
                }
                if (!window.djust._virtualKeyedOp(node, patch, insertNode)) {
                    // Not an initialised virtual list. The server only emits
                    // these for a [dj-virtual] parent, so this means the client
                    // has not mounted the list yet — dropping the op silently
                    // would strand the row.
                    console.warn('[LiveView] %s targeted a node that is not an initialised virtual list', String(patch.type).slice(0, 50));
                    return false;
                }
                break;
            }

            default:
                // Sanitize type for logging
                const safeType = String(patch.type || 'undefined').slice(0, 50);
                console.warn('[LiveView] Unknown patch type:', safeType);
                return false;
        }

        return true;
    } catch (error: any) {
        // Log error without potentially sensitive patch data
        console.error('[LiveView] Error applying patch:', error.message || error);
        return false;
    }
}

/**
 * Apply VDOM patches with optimized batching.
 *
 * Improvements over sequential application:
 * - Groups patches by parent path for batch operations
 * - Uses DocumentFragment for consecutive InsertChild patches on same parent
 * - Skips batching overhead for small patch sets (<=10 patches)
 *
 * @param {Array} patches - VDOM patch list (server-authoritative).
 * @param {HTMLElement|null} [rootEl=null] — optional scoping root for
 *   the patch application. When null (the default path used by every
 *   pre-Phase-B caller), the live view root is resolved via
 *   ``getLiveViewRoot()`` exactly as before — zero regressions for
 *   top-level patches. When non-null (used by Sticky LiveViews Phase B
 *   and the now-wired Phase A child_update path), node lookups,
 *   focus save/restore, and the autofocus query are all scoped to
 *   ``rootEl`` so they cannot spill into or from another view's
 *   subtree.
 */
/**
 * Should the next ``applyPatches`` call wrap its DOM mutations in
 * ``document.startViewTransition()``? All four conditions must hold:
 *
 *   1. ``document`` is defined (not in a worker / non-browser context)
 *   2. ``document.startViewTransition`` is a function (Chrome 111+,
 *      Edge 111+, Safari 18+; Firefox graceful degrade — returns false)
 *   3. ``document.body`` is not null (yes, it can be — early bootstrap,
 *      ``<head>``-only HTML responses, mid-navigation)
 *   4. ``<body dj-view-transitions>`` opt-in attribute is present
 *   5. The user has NOT requested ``prefers-reduced-motion: reduce``
 *      (accessibility — motion-sensitive users get instant patches)
 *
 * Re-evaluated on every patch so dynamic mid-session opt-in via
 * ``document.body.setAttribute('dj-view-transitions', '')`` works.
 */
function _shouldUseViewTransition() {
    if (typeof document === 'undefined') return false;
    if (typeof document.startViewTransition !== 'function') return false;
    if (!document.body) return false;
    if (!document.body.hasAttribute('dj-view-transitions')) return false;
    if (
        typeof window !== 'undefined' &&
        window.matchMedia &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches
    ) {
        return false;
    }
    return true;
}

/**
 * Apply VDOM patches to the DOM. Returns ``Promise<boolean>`` — ``true``
 * on full success, ``false`` if any patch failed (caller may trigger a
 * full re-render fallback).
 *
 * ``changes`` (#4001): an object the call fills with what the patches changed
 * — inserted and removed roots, changed attributes, text-only updates (see
 * ``_summarizeMutations``). The response handler passes it on to
 * ``reinitAfterDOMUpdate`` so the rescans cover the change, not the page. The
 * boolean result stays the return value: every caller tests it.
 *
 * **Two paths**:
 *
 * - **Direct (default)**: just runs the inner patch loop and resolves
 *   with its boolean result.
 * - **Wrapped (opt-in via** ``<body dj-view-transitions>`` **)**: wraps
 *   the inner loop in ``document.startViewTransition()``. The browser
 *   captures a pre-state frame, runs our callback, captures the
 *   post-state, and animates between them (cross-fade by default;
 *   ``view-transition-name`` enables shared-element morphs). We
 *   ``await transition.updateCallbackDone`` so the returned promise
 *   correctly reflects whether the inner loop succeeded — the View
 *   Transitions spec runs the callback in a microtask, NOT
 *   synchronously, so a non-async wrap would lose the boolean
 *   (this was PR #1092's bug).
 *
 * If the View Transitions callback throws, we ``transition.skipTransition()``
 * to abandon the animation and return false so the caller can trigger
 * a full re-render fallback. ADR-013.
 */
export async function applyPatches(patches: Patch[], rootEl: HTMLElement | null = null, applyIf: (() => boolean) | null = null, changes: any = null) {
    if (!patches || patches.length === 0) {
        return true;
    }
    // A frame for a view mounted beside the page view patches its container (#3252).
    if (!rootEl && _activeSlot) rootEl = _activeSlot.root;
    // `applyIf` (#4108) is asked at the last moment, in the same synchronous
    // step as the first mutation: under a View Transition that is the update
    // callback, which runs later than this call. False applies nothing.
    const apply = () => (applyIf && !applyIf() ? false : _applyPatchesInner(patches, rootEl, changes));

    if (_shouldUseViewTransition()) {
        let innerResult = true;
        const transition = document.startViewTransition(() => {
            innerResult = apply();
        });
        try {
            await transition.updateCallbackDone;
        } catch (err) {
            console.error('[djust] applyPatches threw inside View Transition:', err);
            transition.skipTransition();
            return false;
        }
        return innerResult;
    }

    return apply();
}

/**
 * Synchronous inner patch loop, wrapped so every exit renders the virtual
 * lists that keyed ops touched (#2017 iteration 2).
 *
 * The wrap exists because the raw loop has several returns (small-set success,
 * small-set failure, batched success, batched failure) and rendering must
 * happen on all of them, including a throw. Calling the flush from each return
 * site would be four call sites that can drift apart (#1646); `finally` is
 * one. The flush is idempotent and a no-op when nothing is dirty.
 *
 * It runs INSIDE the View Transition callback, not after it — a render after
 * `updateCallbackDone` would land past the transition's snapshot.
 */
function _applyPatchesInner(patches: Patch[], rootEl: HTMLElement | null, changes = null) {
    // #4001: what this batch changed, for the caller to scope its rescans to.
    // Recorded by a MutationObserver rather than by each patch op, so every
    // path that inserts (placements, Replace, subtrees, virtual-list renders,
    // a hook's beforeUpdate) is covered; takeRecords() reads it synchronously.
    // It is the page's long-lived observer (_ambientStart): what was inserted
    // or re-attributed since the last rescan, outside any patch, joins the
    // record too.
    const observer = changes ? _ambientStart() : null;
    if (observer) {
        _ambientCollect(observer.takeRecords());
    } else if (patches && patches.length) {
        // A batch nobody records (a child or sticky view's patches, a cached
        // answer): nothing tells the next scoped rescan what it inserted, so
        // the next reinitAfterDOMUpdate scans the page instead (#4001).
        window.djust._fullRescanPending = true;
    }
    try {
        if (!patches || patches.length === 0) return true;
        return _withBeforeUpdateHooks(rootEl || getLiveViewRoot(),
            () => _applyPatchesInnerRaw(patches, rootEl));
    } finally {
        if (typeof window.djust._flushVirtualKeyedOps === 'function') {
            window.djust._flushVirtualKeyedOps();
        }
        if (observer) {
            _summarizeMutations(observer.takeRecords(), changes);
            _ambientMergeInto(changes);
        }
        window.djust._localBindings?.sync(rootEl || getLiveViewRoot() || document, changes);
    }
}

// #4001 review: a scoped rescan must not see only the patch window. Before it,
// every patch scanned the page, so an element inserted between patches (by a
// hook's mounted(), app code, a virtual list's scroll render) was bound by the
// next patch. One observer, started by the first scoped patch or full rescan
// and kept for the page's life, collects those elements and dj-* changes
// between patches; the next patch's record includes them. Cost follows the
// mutations, not the page. Past _AMBIENT_LIMIT entries it gives up and asks
// for one full rescan instead. `var`: read before this module runs (#1370).
var _ambientObserver: MutationObserver | null = null; // eslint-disable-line no-var
var _ambientAdded: Set<Element> | null = null; // eslint-disable-line no-var
var _ambientAttrs: any = null; // eslint-disable-line no-var
const _AMBIENT_LIMIT = 5000;

function _ambientCollect(records: MutationRecord[]) {
    if (!_ambientAdded) return;
    for (const r of records) {
        if (r.type === 'childList') {
            r.addedNodes.forEach((n: any) => { if (n.nodeType === 1) _ambientAdded!.add(n); });
        } else if (r.type === 'attributes') {
            let names = _ambientAttrs.get(r.target);
            if (!names) _ambientAttrs.set(r.target, names = new Set());
            names.add(r.attributeName);
        }
    }
    if (_ambientAdded.size + _ambientAttrs.size > _AMBIENT_LIMIT) {
        window.djust._fullRescanPending = true;
        _ambientAdded.clear();
        _ambientAttrs.clear();
    }
}

function _ambientStart() {
    if (!_ambientObserver && typeof MutationObserver === 'function') {
        _ambientAdded = new Set();
        _ambientAttrs = new Map();
        _ambientObserver = new MutationObserver(_ambientCollect);
        _ambientObserver.observe(document,
            { subtree: true, childList: true, attributes: true, characterData: true });
    }
    return _ambientObserver;
}

/** A full rescan is about to cover the page: start collecting afresh from here. */
export function _ambientReset() {
    if (!_ambientStart()) return;
    _ambientObserver!.takeRecords();
    _ambientAdded!.clear();
    _ambientAttrs.clear();
}

/** Add what was collected between patches to a patch's record, then forget it. */
function _ambientMergeInto(changes: ChangeSet) {
    if (!_ambientAdded || (!_ambientAdded.size && !_ambientAttrs.size)) return;
    const all = new Set(changes.inserted);
    _ambientAdded.forEach((n: any) => { if (n.isConnected) all.add(n); });
    changes.inserted = Array.from(all).filter((n: any) => {
        for (let p = n.parentNode; p; p = p.parentNode) if (all.has(p)) return false;
        return true;
    });
    _ambientAttrs.forEach((names: string[], el: HTMLElement) => {
        if (!el.isConnected) return;
        const mine = changes.attrs.get(el);
        if (mine) names.forEach((n) => mine.add(n));
        else changes.attrs.set(el, names);
    });
    _ambientAdded.clear();
    _ambientAttrs = new Map();
}

/**
 * Fill `out` with what `records` changed (#4001):
 *
 * - `inserted`: connected elements added, outermost only (a descendant of
 *   another inserted element is covered by it). A moved element counts.
 * - `removed`: nodes taken out and not put back.
 * - `attrs`: Map of element to the Set of attribute names that changed.
 * - `text`: how many text-only changes (character data, text nodes added).
 * - `touched`: Set of the connected elements a record targeted (the element
 *   whose attribute changed, the parent whose children changed, the parent of
 *   changed character data). A hook's subtree changed iff one of these is the
 *   hook element or inside it.
 * - `scoped: true`: the record is complete, so a rescan may use it instead of
 *   walking the page. A caller without it scans the page as before.
 */
export function _summarizeMutations(records: MutationRecord[], out: any) {
    const added = new Set();
    const removed: any[] = [];
    const attrs = new Map();
    const touched = new Set();
    let text = 0;
    for (const r of records) {
        const target = r.type === 'characterData' ? r.target.parentNode : r.target;
        if (target && target.nodeType === 1 && target.isConnected) touched.add(target);
        if (r.type === 'childList') {
            r.addedNodes.forEach((n: any) => { if (n.nodeType === 1) added.add(n); else text++; });
            r.removedNodes.forEach((n: any) => removed.push(n));
        } else if (r.type === 'attributes') {
            let names = attrs.get(r.target);
            if (!names) attrs.set(r.target, names = new Set());
            names.add(r.attributeName);
        } else {
            text++;
        }
    }
    const inserted: any[] = [];
    added.forEach((n: any) => {
        if (!n.isConnected) return;
        for (let p = n.parentNode; p; p = p.parentNode) if (added.has(p)) return;
        inserted.push(n);
    });
    out.inserted = inserted;
    out.removed = removed.filter((n) => !n.isConnected);
    out.attrs = attrs;
    out.text = text;
    out.touched = touched;
    out.scoped = true;
    return out;
}

/**
 * Synchronous inner patch loop. Extracted from the original sync
 * ``applyPatches`` body — no behavior changes, just renamed. The View
 * Transitions wrap above invokes this from inside the
 * ``startViewTransition`` callback; the direct path invokes it
 * unwrapped. Either way, this is the same DOM-mutating loop that has
 * shipped for many releases.
 */
function _applyPatchesInnerRaw(patches: Patch[], rootEl: any = null) {
    if (!patches || patches.length === 0) {
        return true;
    }

    // Save focus state before any DOM mutations (#559 follow-up: focus preservation)
    const focusState = saveFocusState(rootEl);
    const autofocusScope = rootEl || document;
    // #3987: only an element THIS batch inserts can ask for focus. Remember the
    // [autofocus] elements already on the page, and only when a patch can insert
    // one, so a text or attribute update costs no query at all.
    const priorAutofocus = !focusState && patches.some(_patchCanInsert)
        ? new Set(autofocusScope.querySelectorAll('[autofocus]'))
        : null;

    // #2999: one model for every batch size — resolve removals against the
    // pre-batch DOM, remove, place inserts + moves (children and dj-if spans)
    // per parent by final index, then the node patches. See _applyPatchBatch.
    const { ok: successCount, failed: failedCount, failedIndices } = _applyPatchBatch(patches, rootEl);

    if (failedCount > 0) {
        console.error(`[LiveView] ${failedCount}/${patches.length} patches failed (${successCount} succeeded; indices: ${failedIndices.join(', ')})`);
        // Still handle autofocus even when some patches failed (#617)
        _focusInsertedAutofocus(autofocusScope, priorAutofocus);
        restoreFocusState(focusState, rootEl);
        return false;
    }

    // Note: updateHooks() and bindModelElements() are called by
    // reinitAfterDOMUpdate() in the response handler — not here,
    // to avoid double-scanning the DOM.

    // Handle autofocus on dynamically inserted elements (#617)
    // Browser only honors autofocus on initial page load, so we
    // manually focus the first element with autofocus after a patch.
    _focusInsertedAutofocus(autofocusScope, priorAutofocus);

    restoreFocusState(focusState, rootEl);
    return true;
}

// Expose applyPatches on the public namespace for test-side eval and
// third-party hook integration. ``async function`` declarations don't
// always hoist to the host scope under JSDOM's eval; without this
// explicit binding, ``dom.window.eval(clientCode + '...applyPatches...')``
// throws ReferenceError. Public-surface change documented in CHANGELOG.
if (typeof globalThis !== 'undefined') {
    globalThis.djust = globalThis.djust || {};
    globalThis.djust.applyPatches = applyPatches;
    globalThis.djust._summarizeMutations = _summarizeMutations;
    globalThis.djust._ambientReset = _ambientReset;
}
