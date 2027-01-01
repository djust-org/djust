import { teardownEventTransport } from './05-handler-rate-limit.ts';
import { handleEvent } from './11-event-handler.ts';
import { markSlotOf, slotIdFor } from './13b-view-slots.ts';

// ============================================================================
// dj-model — Two-Way Data Binding
// ============================================================================
//
// Automatically syncs form input values with server-side view attributes.
//
// Usage in template:
//   <input type="text" dj-model="search_query" />
//   <textarea dj-model="description"></textarea>
//   <select dj-model="category">...</select>
//   <input type="checkbox" dj-model="is_active" />
//
// Options:
//   dj-model="field_name"              — sync on 'input' event (default)
//   dj-model.lazy="field_name"         — sync on 'change' event (blur)
//   dj-model.debounce-300="field_name" — debounce by 300ms
//
// The bound element is a form control (input, textarea, select) or a
// contenteditable element, whose text is the value. Any other element is bound
// by the plain and unnumbered forms only (dj-model, dj-model.lazy,
// dj-model.debounce).
//
// The server-side ModelBindingMixin handles the 'update_model' event
// and sets the attribute on the view instance.
//
// ============================================================================

// timer key -> {timer, field, value, el}
const _modelDebounceTimers = new Map();

/** Send every debounced dj-model edit still waiting, in the order it was made. */
export function flushModelUpdates() {
    const waiting = Array.from(_modelDebounceTimers.values());
    cancelModelUpdates();
    waiting.forEach(({ field, value, el }) => _sendModelUpdate(field, value, el));
}

/** Drop them: the view they belong to is gone. */
export function cancelModelUpdates() {
    _modelDebounceTimers.forEach(({ timer }) => clearTimeout(timer));
    _modelDebounceTimers.clear();
}

/**
 * Parse dj-model attribute value and modifiers.
 * "field_name" → { field: "field_name", lazy: false, debounce: 0 }
 * With attribute dj-model.lazy="field_name" → { field: "field_name", lazy: true }
 */
function _parseModelAttr(el: HTMLElement) {
    // Check for dj-model.lazy and dj-model.debounce-N
    const attrs = el.attributes;
    let field = null;
    let source = null;
    let lazy = false;
    let debounce = 0;

    for (let i = 0; i < attrs.length; i++) {
        // eslint-disable-next-line security/detect-object-injection
        const name = attrs[i].name;
        if (name === 'dj-model') {
            // eslint-disable-next-line security/detect-object-injection
            field = attrs[i].value;
            source = name;
        } else if (name === 'dj-model.lazy') {
            // eslint-disable-next-line security/detect-object-injection
            field = attrs[i].value;
            source = name;
            lazy = true;
        } else if (name.startsWith('dj-model.debounce')) {
            // eslint-disable-next-line security/detect-object-injection
            field = attrs[i].value;
            source = name;
            const match = name.match(/debounce-?(\d+)/);
            debounce = match ? parseInt(match[1], 10) : 300;
        }
    }

    return { field, lazy, debounce, source };
}

/**
 * Get the current value from a form element.
 */
function _isContentEditable(el: HTMLElement) {
    // A control inside an editable container reports isContentEditable too, but
    // its value is its own.
    if (el.matches('input, textarea, select')) return false;
    if (el.isContentEditable === true) return true;
    const attr = el.getAttribute('contenteditable');
    return attr !== null && attr.toLowerCase() !== 'false';
}

function _getElementValue(el: FormField, field: string) {
    if (_isContentEditable(el)) {
        // innerText keeps the line breaks the user typed; jsdom has none.
        return typeof el.innerText === 'string' ? el.innerText : el.textContent;
    }
    if (el.type === 'checkbox') {
        // A group of same-named checkboxes bound to the same field is one list
        // value, the checked boxes' values, as a <select multiple> is (#3978).
        // Each box writing its own boolean made the last one clicked win.
        if (el.name && field) {
            const scope = el.closest('form') || document;
            const group = Array.from(scope.querySelectorAll('input[type="checkbox"]')).filter(
                box => (box as FormField).name === el.name && _parseModelAttr(box).field === field);
            if (group.length > 1) return group.filter(box => (box as FormField).checked).map(box => (box as FormField).value);
        }
        return el.checked;
    }
    if (el.type === 'radio') {
        // For radio buttons, find the checked one in the same group
        const form = el.closest('form') || document;
        const checked = form.querySelector(`input[name="${el.name}"]:checked`);
        return checked ? (checked as FormField).value : null;
    }
    if (el.tagName === 'SELECT' && el.multiple) {
        return Array.from(el.selectedOptions!).map(o => o.value);
    }
    return el.value;
}

/**
 * Send update_model event to server.
 * Tries direct WebSocket first (synchronous, no loading states needed for model
 * binding), then falls back to handleEvent for HTTP-only scenarios.
 */
function _sendModelUpdate(field: string, value: any, el: HTMLElement) {
    // Fast path: send directly via WebSocket (synchronous)
    const inst = window.djust.liveViewInstance;
    // The element addresses the event to the view it lives in (#3252).
    // While the page is being left only the HTTP path in handleEvent gets through.
    if (!teardownEventTransport && inst && inst.sendEvent && inst.sendEvent('update_model', { field, value }, null, slotIdFor(el))) {
        return;
    }
    // Fallback: handleEvent (includes HTTP fallback, loading states)
    handleEvent('update_model', markSlotOf({ field, value }, el));
}

/**
 * True when `el` is bound and its dj-model attribute is as it was at bind time,
 * so re-parsing it would change nothing. Two property reads and one attribute
 * lookup instead of the attribute walk _bindModel does; anything that does not
 * match (a changed value, a renamed or removed attribute, an attribute added)
 * falls through to _bindModel, which rebuilds the handler (#2858).
 */
function _modelUnchanged(el: HTMLElement) {
    const source = el._djustModelSource;
    return el._djustModelBound === true
        && typeof source === 'string'
        && el.attributes.length === el._djustModelAttrCount
        && el.getAttribute(source) === el._djustModelSourceValue;
}

/**
 * Bind dj-model to a single element.
 */
function _bindModel(el: FormField) {
    const { field, lazy, debounce, source } = _parseModelAttr(el);

    // #2858 — the handler closure captures field / lazy / debounce parsed
    // from the attribute NAME + VALUE at bind time, and an element that
    // survives a morphdom patch keeps BOTH its listener and the
    // `_djustModelBound` marker, so the marker alone cannot justify the
    // skip (#2845/#2855 shape): skip only when the whole parsed tuple is
    // unchanged; evict the old listeners and rebuild from the current
    // attrs otherwise. Re-mark unconditionally after the eviction branch.
    const boundKey = (field || '') + '\u0000' + (lazy ? 'lazy' : '') + '\u0000' + debounce;
    if (el._djustModelBound) {
        if (el._djustModelBoundKey === boundKey) {
            // Same binding; an unrelated attribute came or went.
            el._djustModelAttrCount = el.attributes.length;
            return;
        }
        if (el._djustModelHandler) {
            const staleTypes = el._djustModelEventTypes || [];
            for (const t of staleTypes) {
                el.removeEventListener(t, el._djustModelHandler);
            }
        }
    }
    el._djustModelBound = true;
    el._djustModelBoundKey = boundKey;
    // What _modelUnchanged() compares against.
    el._djustModelSource = source;
    el._djustModelSourceValue = field;
    el._djustModelAttrCount = el.attributes.length;
    if (!field) return;

    // A contenteditable element fires `input` as it is typed in but no
    // `change`; leaving it is its commit point.
    const eventType = lazy ? (_isContentEditable(el) ? 'focusout' : 'change') : 'input';

    const handler = () => {
        const value = _getElementValue(el, field);

        if (debounce > 0) {
            // Keyed by the view the element lives in as well as the field: two
            // views binding the same field name must not drop each other's
            // pending update (#3355).
            const timerKey = `model:${slotIdFor(el) || ''}:${field}`;
            clearTimeout(_modelDebounceTimers.get(timerKey)?.timer);
            const timer = setTimeout(() => {
                _modelDebounceTimers.delete(timerKey);
                _sendModelUpdate(field, value, el);
            }, debounce);
            _modelDebounceTimers.set(timerKey, { timer, field, value, el });
        } else {
            _sendModelUpdate(field, value, el);
        }
    };

    el._djustModelHandler = handler;
    el._djustModelEventTypes = [eventType];
    el.addEventListener(eventType, handler);

    // For checkboxes and radios, also listen on change
    if (el.type === 'checkbox' || el.type === 'radio') {
        el.addEventListener('change', handler);
        el._djustModelEventTypes.push('change');
    }
}

// The spellings a selector can name outright. Queried one selector at a time:
// a comma group is several times slower than its parts in some selector engines
// (jsdom's), and this runs after every DOM update.
const _MODEL_EXACT = ['[dj-model]', '[dj-model\\.lazy]', '[dj-model\\.debounce]'];
// `dj-model.debounce-N` carries its N in the attribute NAME, which no selector
// can match, so these elements are searched by attribute name instead.
const _MODEL_NUMBERED_CANDIDATES = ['input', 'textarea', 'select', '[contenteditable]'];

/**
 * Scan and bind all dj-model elements; with a patch's `changes` (#4001), only
 * those the patch inserted or whose attributes it changed.
 *
 * Runs after every DOM update (#3334), so the common case must be cheap: a page
 * of already-bound inputs costs the native selector matches and a few property
 * reads per element, not an attribute walk (#3355).
 */
export function bindModelElements(root?: Root, changes?: ChangeSet) {
    if (changes && changes.scoped) {
        // #4001: after a patch batch, only what it inserted or re-attributed
        // can hold a new or changed binding.
        changes.inserted.forEach((el: HTMLElement) => {
            _bindModelCandidate(el);
            _bindModelIn(el);
        });
        changes.attrs.forEach((_names: string[], el: HTMLElement) => {
            if (el.isConnected) _bindModelCandidate(el);
        });
        return;
    }
    _bindModelIn(root || document);
}

/**
 * Bind `el` itself when it carries a dj-model attribute it is not bound by:
 * any element for the spellings a selector names, and for dj-model.debounce-N
 * only the elements the full scan considers (_MODEL_NUMBERED_CANDIDATES).
 */
function _bindModelCandidate(el: HTMLElement) {
    if (_modelUnchanged(el)) return;
    if (!_MODEL_EXACT.some(sel => el.matches(sel)) &&
        !_MODEL_NUMBERED_CANDIDATES.some(sel => el.matches(sel))) return;
    const names = el.getAttributeNames();
    for (let i = 0; i < names.length; i++) {
        // eslint-disable-next-line security/detect-object-injection
        if (names[i].startsWith('dj-model')) {
            _bindModel(el);
            return;
        }
    }
}

/** The dj-model elements under `root` (descendants; not `root` itself). */
function _bindModelIn(root: Root) {
    _MODEL_EXACT.forEach(selector => {
        root.querySelectorAll(selector).forEach((el: HTMLElement) => {
            if (!_modelUnchanged(el)) _bindModel(el);
        });
    });

    // dj-model.debounce-N on a control (or contenteditable element)
    _MODEL_NUMBERED_CANDIDATES.forEach(selector => {
        root.querySelectorAll(selector).forEach((el: HTMLElement) => {
            if (_modelUnchanged(el)) return;
            const names = el.getAttributeNames();
            for (let i = 0; i < names.length; i++) {
                // eslint-disable-next-line security/detect-object-injection
                if (names[i].startsWith('dj-model')) {
                    _bindModel(el);
                    break;
                }
            }
        });
    });
}

// Export
window.djust.bindModelElements = bindModelElements;
// What the core calls; absent until this module has run (#4526).
window.djust._modelBinding = { bind: bindModelElements, flush: flushModelUpdates, cancel: cancelModelUpdates };
