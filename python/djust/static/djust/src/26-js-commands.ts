// ============================================================================
// JS Commands — client-side interpreter + fluent chain API
// ============================================================================
//
// Exposes `window.djust.js` as both:
//   - a chain factory: djust.js.show('#modal').addClass('active', {to: '#overlay'}).exec()
//   - a dispatcher for JSON command lists built on the server via djust.js.JS
//
// Template binding integration: event handlers (dj-click, dj-change, etc.)
// detect when the attribute value starts with `[[` (a JSON command list) and
// execute the chain locally instead of sending a server event. The special
// `push` command in a chain DOES send a server event, so you can mix optimistic
// DOM updates with server round-trips in a single handler.
//
// All eleven commands from Phoenix LiveView 1.0 are supported: show, hide,
// toggle, add_class, remove_class, transition, dispatch, focus, set_attr,
// remove_attr, push. The public JS (camelCase) method names are addClass,
// removeClass, setAttr, removeAttr; the serialised ops use snake_case to match
// Phoenix and the Python djust.js.JS helper.
// ============================================================================

(function() {
    if (!window.djust) window.djust = {} as DjustClient;

    // ------------------------------------------------------------------------
    // Target resolution
    // ------------------------------------------------------------------------

    /**
     * Resolve an operation's target into a NodeList-like array of elements.
     *
     * Targets (at most one):
     *   to=<selector>       absolute: document.querySelectorAll
     *   inner=<selector>    scoped to originEl's descendants
     *   closest=<selector>  walk up from originEl
     * (none of the above)   default to originEl itself
     */
    function resolveTargets(args: Params, originEl: HTMLElement) {
        args = args || {};
        if (args.to) {
            try {
                return Array.from(document.querySelectorAll(args.to));
            } catch (err) {
                if (globalThis.djustDebug) console.log('[js-commands] bad to= selector', args.to, err);
                return [];
            }
        }
        if (args.inner && originEl) {
            try {
                return Array.from(originEl.querySelectorAll(args.inner));
            } catch (err) {
                if (globalThis.djustDebug) console.log('[js-commands] bad inner= selector', args.inner, err);
                return [];
            }
        }
        if (args.closest && originEl) {
            try {
                const el = originEl.closest(args.closest);
                return el ? [el] : [];
            } catch (err) {
                if (globalThis.djustDebug) console.log('[js-commands] bad closest= selector', args.closest, err);
                return [];
            }
        }
        return originEl ? [originEl] : [];
    }

    // ------------------------------------------------------------------------
    // Individual command executors
    // ------------------------------------------------------------------------

    function execShow(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        const display = args.display || '';
        targets.forEach(el => {
            el.style.display = display;
            if (!display) el.style.removeProperty('display');
            el.removeAttribute('hidden');
            el.dispatchEvent(new CustomEvent('djust:show', { bubbles: true }));
        });
    }

    function execHide(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        targets.forEach(el => {
            el.style.display = 'none';
            el.dispatchEvent(new CustomEvent('djust:hide', { bubbles: true }));
        });
    }

    function execToggle(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        const display = args.display || '';
        targets.forEach(el => {
            const cs = el.ownerDocument.defaultView.getComputedStyle(el);
            const hidden = cs.display === 'none' || el.hidden;
            if (hidden) {
                el.style.display = display;
                if (!display) el.style.removeProperty('display');
                el.removeAttribute('hidden');
            } else {
                el.style.display = 'none';
            }
        });
    }

    function execAddClass(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        const classes = (args.names || '').split(/\s+/).filter(Boolean);
        targets.forEach(el => el.classList.add(...classes));
    }

    function execRemoveClass(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        const classes = (args.names || '').split(/\s+/).filter(Boolean);
        targets.forEach(el => el.classList.remove(...classes));
    }

    function execTransition(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        const classes = (args.names || '').split(/\s+/).filter(Boolean);
        const time = Number(args.time) || 200;
        targets.forEach(el => {
            el.classList.add(...classes);
            setTimeout(() => {
                el.classList.remove(...classes);
            }, time);
        });
    }

    function execSetAttr(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        // args.attr is a 2-tuple [name, value] (matches Phoenix/the Python helper)
        if (!Array.isArray(args.attr) || args.attr.length < 2) return;
        const [name, value] = args.attr;
        targets.forEach(el => el.setAttribute(name, value));
    }

    function execRemoveAttr(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        const name = typeof args.attr === 'string' ? args.attr : (Array.isArray(args.attr) ? args.attr[0] : null);
        if (!name) return;
        targets.forEach(el => el.removeAttribute(name));
    }

    function execFocus(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        if (targets.length) {
            try {
                targets[0].focus();
            } catch (_err) { /* focus can throw on non-focusable elements */ }
        }
    }

    function execDispatch(args: Params, originEl: HTMLElement) {
        const targets = resolveTargets(args, originEl);
        const name = args.event || 'djust:unnamed';
        const detail = args.detail || {};
        const bubbles = args.bubbles !== false;
        targets.forEach(el => {
            el.dispatchEvent(new CustomEvent(name, { bubbles, detail }));
        });
    }

    async function execPush(args: Params, originEl: HTMLElement, guesses: any, execCtx?: Params) {
        // push op: bridge a chain to a server event. Uses the existing
        // handleEvent() pipeline so debouncing, rate limiting, and the
        // HTTP/WebSocket fallback path all work identically.
        const event = args.event;
        if (!event) return;
        let params = Object.assign({}, args.value || {});
        if (execCtx && execCtx.formFields && typeof window.djust._strictBinding === 'function') {
            const bound = window.djust._strictBinding(
                originEl, event, execCtx.formFields, [], originEl, false
            );
            if (bound === false) {
                if (guesses.length) window.djust._localBindings.release(guesses.splice(0));
                return;
            }
            params = Object.assign({}, bound, params);
            if (originEl) params._targetElement = originEl;
        } else if (execCtx && execCtx.formFields) {
            params = Object.assign({}, execCtx.formFields, params);
            if (originEl) params._targetElement = originEl;
        }
        // The explicit push value is the application payload; the server
        // validates it against the handler's contract.
        // The chain's optimistic local writes so far are this event's to answer.
        const owned = guesses.splice(0);
        if (owned.length) window.djust._localBindings.claim(params, owned);
        if (args.page_loading && window.djust.pageLoading && window.djust.pageLoading.start) {
            try { window.djust.pageLoading.start(); } catch (_) {}
        }
        try {
            if (typeof window.djust.handleEvent === 'function') {
                if (originEl && typeof window.djust._markSlotOf === 'function') window.djust._markSlotOf(params, originEl);
                await window.djust.handleEvent(event, params);
            }
        } finally {
            // pageLoading exposes start/finish — there is no stop(), so the
            // old `.stop` check left the bar at 90% forever (#2965).
            if (args.page_loading && window.djust.pageLoading && window.djust.pageLoading.finish) {
                try { window.djust.pageLoading.finish(); } catch (_) {}
            }
        }
    }

    function execLocal(args: Params, originEl: HTMLElement, guesses: any, toggle: boolean) {
        const guess = window.djust._localBindings?.write(originEl, args, toggle);
        if (guess) guesses.push(guess);
    }

    const execListOp = async (args: Params, originEl: HTMLElement, guesses: any, pos: string | null) => {
        // A chain built in code: no attribute told the page to load the module.
        if (!window.djust._localBindings) await window.djust.loadClientChunk?.('local-bindings');
        const lb = window.djust._localBindings;
        const targets = resolveTargets(args, originEl);
        const created = pos ? lb?.optimisticInsert(targets, args, originEl, pos) : lb?.optimisticRemove(targets, args);
        if (created) guesses.push(...created);
    };

    const COMMAND_TABLE: Params = {
        show: execShow,
        hide: execHide,
        toggle: execToggle,
        add_class: execAddClass,
        addClass: execAddClass,          // alias for chains built client-side
        remove_class: execRemoveClass,
        removeClass: execRemoveClass,
        transition: execTransition,
        set_attr: execSetAttr,
        setAttr: execSetAttr,
        remove_attr: execRemoveAttr,
        removeAttr: execRemoveAttr,
        focus: execFocus,
        dispatch: execDispatch,
        push: execPush,
        set_local: (args: Params, origin: HTMLElement, guesses: any) => execLocal(args, origin, guesses, false),
        toggle_local: (args: Params, origin: HTMLElement, guesses: any) => execLocal(args, origin, guesses, true),
        optimistic_append: (a: Params, o: HTMLElement, g: any) => execListOp(a, o, g, 'append'),
        optimistic_prepend: (a: Params, o: HTMLElement, g: any) => execListOp(a, o, g, 'prepend'),
        optimistic_remove: (a: Params, o: HTMLElement, g: any) => execListOp(a, o, g, null),
    };

    // ------------------------------------------------------------------------
    // User-registered custom commands (ADR-025)
    // ------------------------------------------------------------------------

    const EXT_REGISTRY = new Map();

    function registerCommand(name: string, fn: (...args: any[]) => any) {
        if (typeof name !== 'string' || !name) {
            throw new Error('[js-commands] register(): name must be a non-empty string');
        }
        if (name.includes('.')) {
            throw new Error(`[js-commands] register('${name}'): names must not contain "."`);
        }
        if (typeof fn !== 'function') {
            throw new Error(`[js-commands] register('${name}'): implementation must be a function`);
        }
        if (Object.prototype.hasOwnProperty.call(COMMAND_TABLE, name)) {
            // Loud upgrade failure by design (ADR-025): if djust later promotes
            // a name to built-in, this register() call starts throwing at page
            // load — never a silent behavior change.
            throw new Error(`[js-commands] register('${name}'): collides with a djust built-in command`);
        }
        if (EXT_REGISTRY.has(name) && globalThis.djustDebug) {
            console.warn('[js-commands] register(%s): overwriting earlier registration', name);
        }
        EXT_REGISTRY.set(name, fn);
    }

    /** Smallest-edit-distance registered name within distance 2, or null. */
    function _didYouMean(name: string) {
        let best = null;
        let bestD = 3;
        for (const cand of EXT_REGISTRY.keys()) {
            const d = _editDistance(name, cand);
            if (d < bestD) { bestD = d; best = cand; }
        }
        return best;
    }

    function _editDistance(a: any, b: any) {
        if (Math.abs(a.length - b.length) > 2) return 3; // early out, cap at 3
        const prev = new Array(b.length + 1);
        // eslint-disable-next-line security/detect-object-injection -- j is a bounded loop counter, not user-controlled data.
        for (let j = 0; j <= b.length; j++) prev[j] = j;
        for (let i = 1; i <= a.length; i++) {
            let diag = prev[0];
            prev[0] = i;
            for (let j = 1; j <= b.length; j++) {
                // eslint-disable-next-line security/detect-object-injection -- see above
                const tmp = prev[j];
                // eslint-disable-next-line security/detect-object-injection -- see above
                prev[j] = Math.min(
                    // eslint-disable-next-line security/detect-object-injection -- see above
                    prev[j] + 1,
                    prev[j - 1] + 1,
                    diag + (a[i - 1] === b[j - 1] ? 0 : 1)
                );
                diag = tmp;
            }
        }
        return prev[b.length];
    }

    function _reportUnknownExt(name: string) {
        const suggestion = _didYouMean(name);
        const msg =
            `Unknown custom JS command "${name}" — no ` +
            `window.djust.commands.register('${name}', fn) has run.` +
            (suggestion ? ` Did you mean "${suggestion}"?` : '');
        // %s parameterization: `name` originates from a DOM attribute (#1124).
        console.error('[js-commands] %s', msg);
        if (window.DEBUG_MODE) {
            window.dispatchEvent(new CustomEvent('djust:error', {
                detail: {
                    error: msg,
                    hint: 'Register the command in your static JS before it is invoked. See docs/website/guides/js-commands.md#custom-commands (ADR-025).',
                },
            }));
        }
    }

    // ------------------------------------------------------------------------
    // Chain execution
    // ------------------------------------------------------------------------

    /**
     * Execute a parsed op list against the event origin element.
     * ops: array of [opName, args] tuples.
     */
    async function executeOps(ops: any[], originEl: HTMLElement, execCtx?: Params) {
        if (!Array.isArray(ops)) return;
        // Optimistic local writes and list mutations waiting for the chain's next push.
        const guesses: any[] = [];
        for (const entry of ops) {
            if (!Array.isArray(entry) || entry.length < 1) continue;
            const [opName, args] = entry;
            // eslint-disable-next-line security/detect-object-injection
            const fn = COMMAND_TABLE[opName];
            if (!fn) {
                if (typeof opName === 'string' && opName.startsWith('ext.')) {
                    const extName = opName.slice(4);
                    const extFn = EXT_REGISTRY.get(extName);
                    if (!extFn) {
                        _reportUnknownExt(extName);
                        continue;
                    }
                    try {
                        // Custom-command contract (ADR-025):
                        // fn(targets, args, originEl), await handles sync+async.
                        await extFn(resolveTargets(args || {}, originEl), args || {}, originEl);
                    } catch (err) {
                        console.error('[js-commands] ext command %s failed:', extName, err);
                    }
                    continue;
                }
                if (globalThis.djustDebug) console.log('[js-commands] unknown op', opName);
                continue;
            }
            try {
                // Some ops are async (push); others are sync. Await handles both.
                await fn(args || {}, originEl, guesses, execCtx);
            } catch (err) {
                if (globalThis.djustDebug) console.log('[js-commands] op failed', opName, err);
            }
        }
        if (guesses.length) {
            if (globalThis.djustDebug) console.warn('[js-commands] optimistic write without a later push: undone');
            window.djust._localBindings.release(guesses);
        }
    }

    /**
     * Parse an attribute value into an op list if it looks like a JSON array.
     * Returns null if the value is a plain event name (existing behavior).
     */
    function parseCommandValue(value: any) {
        if (typeof value !== 'string') return null;
        const trimmed = value.trim();
        if (!trimmed.startsWith('[')) return null;
        try {
            const parsed = JSON.parse(trimmed);
            if (Array.isArray(parsed) && parsed.length > 0 && Array.isArray(parsed[0])) {
                return parsed;
            }
        } catch (_) {
            return null;
        }
        return null;
    }

    /**
     * Public entry point for the event-binding layer: given an attribute
     * value and the element that fired the event, either execute a JS
     * Command chain (returning true) or bail out so the caller can fall
     * back to the legacy event-name behavior (returning false).
     */
    async function tryExecuteAttribute(value: any, originEl: HTMLElement, execCtx?: Params) {
        const ops = parseCommandValue(value);
        if (!ops) return false;
        await executeOps(ops, originEl, execCtx);
        return true;
    }

    // ------------------------------------------------------------------------
    // Fluent chain API (mirrors the Python djust.js.JS helper)
    // ------------------------------------------------------------------------

    function JSChain(this: JSChain, ops?: any[]) {
        this.ops = ops ? ops.slice() : [];
    }

    function _chainAdd(chain: any, op: any, args: Params) {
        const next = new (JSChain as any)(chain.ops);
        next.ops.push([op, args || {}]);
        return next;
    }

    JSChain.prototype.show = function(selector: string, options?: Params) {
        const args = Object.assign({}, options || {});
        if (selector) args.to = selector;
        return _chainAdd(this, 'show', args);
    };

    JSChain.prototype.hide = function(selector: string, options?: Params) {
        const args = Object.assign({}, options || {});
        if (selector) args.to = selector;
        return _chainAdd(this, 'hide', args);
    };

    JSChain.prototype.toggle = function(selector: string, options?: Params) {
        const args = Object.assign({}, options || {});
        if (selector) args.to = selector;
        return _chainAdd(this, 'toggle', args);
    };

    JSChain.prototype.addClass = function(names: string | string[], options?: Params) {
        const args = Object.assign({ names: names }, options || {});
        return _chainAdd(this, 'add_class', args);
    };

    JSChain.prototype.removeClass = function(names: string | string[], options?: Params) {
        const args = Object.assign({ names: names }, options || {});
        return _chainAdd(this, 'remove_class', args);
    };

    JSChain.prototype.transition = function(names: string | string[], options?: Params) {
        const args = Object.assign({ names: names, time: 200 }, options || {});
        return _chainAdd(this, 'transition', args);
    };

    JSChain.prototype.setAttr = function(name: string, value: any, options?: Params) {
        const args = Object.assign({ attr: [name, value] }, options || {});
        return _chainAdd(this, 'set_attr', args);
    };

    JSChain.prototype.removeAttr = function(name: string, options?: Params) {
        const args = Object.assign({ attr: name }, options || {});
        return _chainAdd(this, 'remove_attr', args);
    };

    JSChain.prototype.focus = function(selector: string, options?: Params) {
        const args = Object.assign({}, options || {});
        if (selector) args.to = selector;
        return _chainAdd(this, 'focus', args);
    };

    JSChain.prototype.dispatch = function(event: string, options?: Params) {
        const args = Object.assign({ event: event, bubbles: true }, options || {});
        return _chainAdd(this, 'dispatch', args);
    };

    JSChain.prototype.push = function(event: string, options?: Params) {
        const args = Object.assign({ event: event }, options || {});
        return _chainAdd(this, 'push', args);
    };

    JSChain.prototype.ext = function(name: string, options?: Params) {
        return _chainAdd(this, 'ext.' + name, Object.assign({}, options || {}));
    };

    JSChain.prototype.setLocal = function(key: string, value: any, options?: Params) {
        return _chainAdd(this, 'set_local', Object.assign({ key, value }, options || {}));
    };

    JSChain.prototype.toggleLocal = function(key: string, options?: Params) {
        return _chainAdd(this, 'toggle_local', Object.assign({ key }, options || {}));
    };

    JSChain.prototype.optimisticAppend = function(this: any, selector: string, options?: Params) {
        const args: Params = Object.assign({}, options || {});
        if (selector) args.to = selector;
        return _chainAdd(this, 'optimistic_append', args);
    };

    JSChain.prototype.optimisticPrepend = function(this: any, selector: string, options?: Params) {
        const args: Params = Object.assign({}, options || {});
        if (selector) args.to = selector;
        return _chainAdd(this, 'optimistic_prepend', args);
    };

    JSChain.prototype.optimisticRemove = function(this: any, selector: string, options?: Params) {
        const args: Params = Object.assign({}, options || {});
        if (selector) args.to = selector;
        return _chainAdd(this, 'optimistic_remove', args);
    };

    /**
     * Run the chain against ``originEl`` (or the document body if omitted).
     * Returns a promise that resolves when every op is complete — relevant
     * because `push` round-trips to the server.
     */
    JSChain.prototype.exec = async function(originEl: HTMLElement) {
        return executeOps(this.ops, originEl || document.body);
    };

    JSChain.prototype.toString = function() {
        return JSON.stringify(this.ops);
    };

    // ------------------------------------------------------------------------
    // Factory: djust.js.show(...) starts a new chain; djust.js.chain() exposes
    // an empty chain for hooks that want to build one up.
    // ------------------------------------------------------------------------

    const factory = {
        chain: function() { return new (JSChain as any)(); },
        show: function(selector: string, options?: Params) { return new (JSChain as any)().show(selector, options); },
        hide: function(selector: string, options?: Params) { return new (JSChain as any)().hide(selector, options); },
        toggle: function(selector: string, options?: Params) { return new (JSChain as any)().toggle(selector, options); },
        addClass: function(names: string | string[], options?: Params) { return new (JSChain as any)().addClass(names, options); },
        removeClass: function(names: string | string[], options?: Params) { return new (JSChain as any)().removeClass(names, options); },
        transition: function(names: string | string[], options?: Params) { return new (JSChain as any)().transition(names, options); },
        setAttr: function(name: string, value: any, options?: Params) { return new (JSChain as any)().setAttr(name, value, options); },
        removeAttr: function(name: string, options?: Params) { return new (JSChain as any)().removeAttr(name, options); },
        focus: function(selector: string, options?: Params) { return new (JSChain as any)().focus(selector, options); },
        dispatch: function(event: string, options?: Params) { return new (JSChain as any)().dispatch(event, options); },
        push: function(event: string, options?: Params) { return new (JSChain as any)().push(event, options); },
        setLocal: function(key: string, value: any, options?: Params) { return new (JSChain as any)().setLocal(key, value, options); },
        toggleLocal: function(key: string, options?: Params) { return new (JSChain as any)().toggleLocal(key, options); },
        optimisticAppend: function(selector: string, options?: Params) { return new (JSChain as any)().optimisticAppend(selector, options); },
        optimisticPrepend: function(selector: string, options?: Params) { return new (JSChain as any)().optimisticPrepend(selector, options); },
        optimisticRemove: function(selector: string, options?: Params) { return new (JSChain as any)().optimisticRemove(selector, options); },
        ext: function(name: string, options?: Params) { return new (JSChain as any)().ext(name, options); },

        // Internal hooks used by the event-binding layer:
        _executeOps: executeOps,
        _tryExecuteAttribute: tryExecuteAttribute,
        _parseCommandValue: parseCommandValue,
        _JSChain: JSChain,
    };

    window.djust.js = factory;

    window.djust.commands = {
        register: registerCommand,
        // Exposed for the debug panel and tests; not a public API.
        _registry: EXT_REGISTRY,
    };
})();
