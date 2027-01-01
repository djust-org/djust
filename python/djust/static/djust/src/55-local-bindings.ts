// ADR-045: app-authored local state and presentation-only bindings.
(function () {
    const scopeSelector = '[data-dj-local]';
    const bindingSelector = '[data-dj-local-bind]';
    const mountSelector = '[dj-view],[dj-root],[data-djust-embedded],[dj-sticky-root]';
    const ignoredSelector = '[dj-update="ignore"]';
    const attributes = new Set(['hidden', 'aria-expanded', 'aria-pressed', 'aria-selected']);
    const keyPattern = /^[a-z][a-z0-9_]{0,31}$/;
    const maxBytes = 2048;
    // An unanswered optimistic write is undone after this long. A later answer
    // still shows the server's value, so a slow network costs a flicker only.
    const guessTimeoutMs = 10000;
    const scopes = new WeakMap();
    const mountedScopes = new Set();
    const overlays = new Map();
    // Event ref, or async batch token, -> the optimistic writes it answers.
    const awaiting = new Map();
    // Event params -> the optimistic writes the event will answer. Kept beside
    // the params, so no payload key is reserved and nothing reaches the server.
    const claims = new WeakMap();
    const activeListInserts = new Set<any>();
    let pageEpoch = 0;

    const PENDING_ATTR = 'data-dj-optimistic-pending';
    const FIELD_ATTR = 'data-dj-optimistic-field';
    const PENDING_CLS = 'dj-optimistic-pending';
    const BAD_TAGS = new Set(['script', 'style', 'iframe', 'object', 'embed', 'link', 'meta']);
    const BAD_ATTRS = new Set(['style', 'srcdoc', 'href', 'src', 'action', 'formaction']);

    function isBounded(raw: string | null) {
        return raw!.length <= maxBytes && new Blob([raw!]).size <= maxBytes;
    }

    function parseObject(raw: string | null) {
        if (!raw || !isBounded(raw)) return null;
        try {
            const parsed = JSON.parse(raw);
            return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
        } catch (_) {
            return null;
        }
    }

    function readScope(element: HTMLElement) {
        const raw = element.getAttribute('data-dj-local');
        const mount = element.closest(mountSelector);
        if (!mount || element.closest(ignoredSelector)) return null;
        const view = mount.getAttribute('dj-view');
        const epoch = mount.closest('[dj-sticky-root]') ? 0 : pageEpoch;
        const previous = scopes.get(element);
        const sameMount = previous?.mount === mount && previous.view === view && previous.epoch === epoch;
        if (sameMount && previous.raw === raw) return previous.seed ? previous : null;
        const object = parseObject(raw);
        const entries = Object.entries(object || {});
        const seed = object && entries.length <= 16 && entries.every(([key, value]) =>
            keyPattern.test(key) && (typeof value === 'string' || typeof value === 'boolean'))
            ? new Map(entries) : null;
        if (sameMount && seed && previous.seed?.size === seed.size &&
            entries.every(([key, value]) => previous.seed.get(key) === value)) {
            previous.raw = raw;
            return previous;
        }
        // Unanswered guesses outlive a new declaration (the answer to an earlier
        // event, a server push): they stay on top of the new values.
        const guesses = sameMount && seed
            ? previous.guesses.filter(({ key, value }: any) => typeof value === typeof seed.get(key)) : [];
        const scope = { raw, mount, view, epoch, seed, values: new Map(seed), guesses, byKey: new Map() };
        scopes.set(element, scope);
        mountedScopes.add(element);
        return seed ? scope : null;
    }

    function ownerOf(element: HTMLElement) {
        if (!element?.isConnected || element.closest(ignoredSelector)) return null;
        const owner = element.closest(scopeSelector);
        if (!owner || owner.closest(mountSelector) !== element.closest(mountSelector)) return null;
        return readScope(owner);
    }

    function compile(expression: string, values: any) {
        if (typeof expression === 'string' && typeof values.get(expression) === 'boolean') {
            return { key: expression, op: 'bool' };
        }
        if (!Array.isArray(expression)) return null;
        const [op, key, literal] = expression;
        if (op === 'not' && expression.length === 2 && typeof values.get(key) === 'boolean') {
            return { key, op };
        }
        if ((op === 'eq' || op === 'ne') && expression.length === 3 &&
            typeof values.get(key) === 'string' && typeof literal === 'string') {
            return { key, op, literal };
        }
        return null;
    }

    function writeAttribute(element: HTMLElement, attribute: string, value: any) {
        if (element.getAttribute(attribute) === value) return;
        if (value === null) element.removeAttribute(attribute);
        else element.setAttribute(attribute, value);
    }

    // What the page shows for a key: its latest unanswered guess, else its value.
    function shown(scope: any, key: string) {
        const guess = scope.guesses.filter((item: any) => item.key === key).pop();
        return guess ? guess.value : scope.values.get(key);
    }

    function apply(binding: any) {
        const { element, attribute, scope, key, op, literal } = binding;
        const value = shown(scope, key);
        let result = value;
        if (op === 'not') result = !value;
        else if (op === 'eq') result = value === literal;
        else if (op === 'ne') result = value !== literal;
        writeAttribute(element, attribute, attribute === 'hidden' ? (result ? '' : null) : String(result));
    }

    function syncElement(element: HTMLElement) {
        const previous = overlays.get(element);
        const raw = element.getAttribute('data-dj-local-bind');
        const scope = raw === null ? null : ownerOf(element);
        const next = new Map();
        const object = scope && parseObject(raw);
        for (const [attribute, expression] of Object.entries(object || {})) {
            if (!attributes.has(attribute) || window.djust.isIgnoredAttr?.(element, attribute) ||
                (attribute === 'hidden' && element.hasAttribute('data-djust-activity'))) continue;
            const compiled = compile(expression as string, scope.values);
            if (!compiled) continue;
            const prior = previous?.get(attribute);
            const fallback = prior ? prior.fallback : element.getAttribute(attribute);
            const binding = { element, attribute, scope, fallback, ...compiled };
            next.set(attribute, binding);
        }
        for (const binding of previous?.values() || []) {
            const { scope: oldScope, key, attribute, fallback } = binding;
            const subscribers = oldScope.byKey.get(key);
            subscribers.delete(binding);
            if (!subscribers.size) oldScope.byKey.delete(key);
            if (element.isConnected && !next.has(attribute)) writeAttribute(element, attribute, fallback);
        }
        if (!next.size) {
            overlays.delete(element);
            return;
        }
        overlays.set(element, next);
        for (const binding of next.values()) {
            if (!scope.byKey.has(binding.key)) scope.byKey.set(binding.key, new Set());
            scope.byKey.get(binding.key).add(binding);
            apply(binding);
        }
    }

    function sync(root = document, changes: any = null) {
        if (!root.querySelectorAll) return;
        for (const element of overlays.keys()) {
            if (!element.isConnected || (root.contains(element) && !element.matches(bindingSelector))) {
                syncElement(element);
            }
        }
        for (const element of (mountedScopes as Iterable<any>)) {
            if (!element.isConnected || !element.matches(scopeSelector) || !element.closest(mountSelector) ||
                element.closest(ignoredSelector)) {
                scopes.delete(element as HTMLElement);
                mountedScopes.delete(element);
            }
        }
        const selector = scopeSelector + ',' + bindingSelector;
        const elements = new Set();
        function collect(subtree: any) {
            if (subtree.matches?.(selector)) elements.add(subtree);
            subtree.querySelectorAll(selector).forEach((element: HTMLElement) => elements.add(element));
        }
        if (changes?.scoped) {
            changes.inserted.forEach(collect);
            const ownerAttrs = ['data-dj-local', 'dj-update', 'dj-view', 'dj-root',
                'data-djust-embedded', 'dj-sticky-root'];
            changes.attrs.forEach((names: any, element: HTMLElement) => {
                if (!element.isConnected) return;
                if (ownerAttrs.some((name) => names.has(name))) collect(element);
                else if (names.has('data-dj-local-bind') || names.has('dj-ignore-attrs') ||
                    names.has('data-djust-activity')) elements.add(element);
            });
        } else {
            collect(root);
        }
        for (const element of (elements as Iterable<any>)) {
            if (element.matches(scopeSelector)) readScope(element as HTMLElement);
            if (element.matches(bindingSelector) || overlays.has(element)) syncElement(element as HTMLElement);
        }
    }

    // Capture the server's value even when it happens to match the overlay.
    function capture(element: HTMLElement, attribute: string, value: any) {
        const binding = overlays.get(element)?.get(attribute);
        if (!binding) return false;
        binding.fallback = value;
        return true;
    }

    function captureMorph(element: HTMLElement, desired: HTMLElement) {
        const bindings = overlays.get(element);
        if (!bindings) return null;
        for (const binding of bindings.values()) {
            binding.fallback = desired.getAttribute(binding.attribute);
        }
        return bindings;
    }

    function write(origin: HTMLElement, args: Params, toggle: HTMLElement) {
        const scope = ownerOf(origin);
        if (!scope?.values.has(args.key)) return;
        const previous = shown(scope, args.key);
        if (toggle && typeof previous !== 'boolean') return;
        const value = toggle ? !previous : args.value;
        if (typeof value !== typeof previous) return;
        // An ordinary write that agrees with a waiting guess still makes it final.
        if (value === previous && (args.optimistic === true ||
            !scope.guesses.some((item: any) => item.key === args.key))) return;
        if (typeof value === 'string' && !isBounded(value)) return;
        let guess = null;
        if (args.optimistic === true) {
            guess = { element: origin.closest(scopeSelector), key: args.key, value, sent: false };
            startTimer(guess);
            scope.guesses.push(guess);
        } else {
            // An ordinary write is final: no earlier guess may undo it.
            scope.guesses = scope.guesses.filter((item: any) => item.key !== args.key);
            scope.values.set(args.key, value);
        }
        refresh(scope, args.key);
        return guess;
    }

    function refresh(scope: any, key: string) {
        for (const binding of scope.byKey.get(key) || []) {
            if (ownerOf(binding.element) === scope) apply(binding);
        }
    }

    function startTimer(guess: any) {
        clearTimeout(guess.timer);
        guess.timer = setTimeout(() => finish(guess, 'timeout'), guessTimeoutMs);
    }

    const findInput = (sel: any, origin: HTMLElement): any => {
        if (typeof sel !== 'string' || !sel) return null;
        try { return origin?.closest?.('form')?.querySelector(sel) || document.querySelector(sel); }
        catch (_) { return null; }
    };

    const findSlot = (node: HTMLElement, name: string): any =>
        node.getAttribute?.(FIELD_ATTR) === name ? node
            : Array.from(node.querySelectorAll(`[${FIELD_ATTR}]`)).find((el) => el.getAttribute(FIELD_ATTR) === name) || null;

    function buildListNode(args: Params, origin: HTMLElement, pos: string) {
        const cleared: any[] = [];
        const seen = new Set();
        const track = (el: any) => {
            if (el && typeof el.value === 'string' && !seen.has(el)) { seen.add(el); cleared.push({ el, prev: el.value }); }
        };
        const input = args.from_input ? findInput(args.from_input, origin) : null;
        const inputText = input && typeof input.value === 'string' ? input.value : null;
        track(input);
        if (args.from_input && args.text === undefined && !args.fields && !inputText?.trim()) return null;
        let node = null;
        if (args.template) {
            let tpl = null;
            try { tpl = document.querySelector(args.template); } catch (_) { /* invalid selector */ }
            if (tpl?.tagName !== 'TEMPLATE' || !tpl.content.firstElementChild) return null;
            node = tpl.content.firstElementChild.cloneNode(true);
            if (args.fields && typeof args.fields === 'object') {
                for (const [name, spec] of Object.entries(args.fields)) {
                    const src = typeof spec === 'string' && /^[#.\[]/.test(spec) ? findInput(spec, origin) : null;
                    track(src);
                    const slot = findSlot(node, name);
                    if (slot) slot.textContent = src && typeof src.value === 'string' ? src.value : (typeof spec === 'string' ? spec : '');
                }
            } else if (inputText !== null || args.text !== undefined) {
                const slot = node.hasAttribute(FIELD_ATTR) ? node : node.querySelector(`[${FIELD_ATTR}]`);
                (slot || node).textContent = inputText !== null ? inputText : String(args.text);
            }
        } else {
            const tag = String(args.tag || 'li').toLowerCase();
            if (!/^[a-z][a-z0-9-]*$/.test(tag) || BAD_TAGS.has(tag)) return null;
            node = document.createElement(tag);
            node.textContent = inputText !== null ? inputText : (args.text !== undefined ? String(args.text) : '');
        }
        if (args.class_name) String(args.class_name).split(/\s+/).filter(Boolean).forEach((c) => node.classList.add(c));
        if (args.attrs && typeof args.attrs === 'object') {
            for (const [k, v] of Object.entries(args.attrs)) {
                const low = k.toLowerCase();
                if (/^[a-zA-Z][a-zA-Z0-9_:-]*$/.test(k) && !low.startsWith('on') && !BAD_ATTRS.has(low)) {
                    node.setAttribute(k, String(v));
                }
            }
        }
        node.classList.add(PENDING_CLS);
        node.setAttribute(PENDING_ATTR, pos);
        node.setAttribute('aria-busy', 'true');
        return { node, cleared };
    }

    function optimisticInsert(targets: HTMLElement[], args: Params, origin: HTMLElement, pos: string) {
        const created = [];
        for (const container of targets || []) {
            if (!container?.isConnected) continue;
            const built = buildListNode(args, origin, pos);
            if (!built) continue;
            if (pos === 'prepend') container.prepend(built.node);
            else container.append(built.node);
            if (args.clear_input) built.cleared.forEach((e) => { e.el.value = ''; });
            const guess = {
                kind: 'list_insert', op: 'optimistic_' + pos, container, node: built.node, pos,
                cleared: args.clear_input ? built.cleared : [], sent: false, settled: false,
            };
            activeListInserts.add(guess);
            startTimer(guess);
            created.push(guess);
        }
        return created;
    }

    function optimisticRemove(targets: HTMLElement[], args: Params) {
        const created = [];
        const cls = String(args.pending_class || PENDING_CLS);
        for (const el of targets || []) {
            if (!el?.isConnected) continue;
            const snap = {
                hidden: el.getAttribute('hidden'), aria: el.getAttribute('aria-hidden'),
                pending: el.getAttribute(PENDING_ATTR), hadCls: el.classList.contains(cls),
            };
            el.setAttribute('hidden', '');
            el.setAttribute('aria-hidden', 'true');
            el.setAttribute(PENDING_ATTR, 'remove');
            el.classList.add(cls);
            const guess = { kind: 'list_remove', op: 'optimistic_remove', el, cls, snap, sent: false, settled: false };
            startTimer(guess);
            created.push(guess);
        }
        return created;
    }

    function detachListGuesses() {
        for (const g of activeListInserts) { if (!g.settled && g.node.isConnected) g.node.remove(); }
    }

    function reattachListGuesses() {
        for (const g of activeListInserts) {
            if (!g.settled && g.container?.isConnected && !g.node.isConnected) {
                if (g.pos === 'prepend') g.container.prepend(g.node);
                else g.container.append(g.node);
            }
        }
    }

    function finishListGuess(g: any, status: string) {
        if (g.settled) return;
        g.settled = true;
        clearTimeout(g.timer);
        const ok = status === 'ok';
        const fire = (target: any) => {
            if (!ok && target?.isConnected) {
                target.dispatchEvent(new CustomEvent('djust:optimistic-rollback', {
                    bubbles: true, detail: { op: g.op, reason: status },
                }));
            }
        };
        if (g.kind === 'list_insert') {
            activeListInserts.delete(g);
            if (g.node.isConnected) g.node.remove();
            if (!ok) g.cleared.forEach((e: any) => { if (e.el?.isConnected && e.el.value === '') e.el.value = e.prev || ''; });
            fire(g.container);
        } else if (g.el?.isConnected) {
            writeAttribute(g.el, 'hidden', g.snap.hidden);
            writeAttribute(g.el, 'aria-hidden', g.snap.aria);
            writeAttribute(g.el, PENDING_ATTR, g.snap.pending);
            if (!g.snap.hadCls) g.el.classList.remove(g.cls);
            fire(g.el);
        }
    }

    /**
     * End one optimistic write. Its layer is removed either way. Answered
     * (`ok`), the key takes the value the server declares, which the answer's
     * DOM change has already updated; otherwise the value from before the guess
     * shows again. A newer guess for the key stays on top in both cases; an
     * older one ends with an answer, which is newer than it.
     */
    function finish(guess: any, status: string) {
        if (guess.kind === 'list_insert' || guess.kind === 'list_remove') {
            finishListGuess(guess, status);
            return;
        }
        clearTimeout(guess.timer);
        const { element, key } = guess;
        const scope = scopes.get(element);
        const index = scope ? scope.guesses.indexOf(guess) : -1;
        if (index < 0) return;
        const answered = status === 'ok';
        const newer = scope.guesses.some((item: any, at: number) => at > index && item.key === key);
        scope.guesses = scope.guesses.filter((item: any, at: number) =>
            at > index || (at < index && !(answered && item.key === key)));
        if (answered) scope.values.set(key, scope.seed.get(key));
        refresh(scope, key);
        // A dropped event whose guess a later one replaced took nothing back.
        if (!answered && element.isConnected && !(status === 'cancelled' && newer)) {
            element.dispatchEvent(new CustomEvent('djust:local-rollback', {
                bubbles: true, detail: { key, reason: status },
            }));
        }
    }

    /** These writes are for the event about to be sent with `params`. */
    function claim(params: Params, guesses: any) {
        claims.set(params, guesses);
    }

    /** The event with `params` went out as `ref`, if it carries any writes. */
    function track(params: Params, ref: any) {
        const guesses = claims.get(params);
        if (!guesses) return false;
        for (const guess of guesses) {
            guess.sent = true;
            startTimer(guess);
        }
        awaiting.set(ref, guesses);
        return true;
    }

    /**
     * The event with `params` waits in the offline queue (#4531): its writes
     * stay until `settle(key)`, without the time limit of a sent event.
     */
    function hold(params: Params, key: string) {
        const guesses = claims.get(params);
        if (!guesses) return;
        for (const [ref, held] of awaiting) if (held === guesses) awaiting.delete(ref);
        for (const guess of guesses) {
            guess.sent = true;
            clearTimeout(guess.timer);
        }
        awaiting.set(key, guesses);
    }

    /** `ref` (an event ref or an async batch token) is over. */
    function settle(ref: any, status: string) {
        const guesses = awaiting.get(ref);
        if (!guesses) return;
        awaiting.delete(ref);
        guesses.forEach((guess: any) => finish(guess, status));
    }

    /**
     * The answer to event `data.ref` is in the page. While its handler still
     * works in the background, the answer that counts is the batch's end;
     * `batchHeld` is false when the connection took the batch with it.
     */
    function answered(data: ServerFrame, batchHeld: any, fallbackRef?: any) {
        const ref = data.ref !== undefined ? data.ref : fallbackRef;
        const guesses = awaiting.get(ref);
        if (!guesses) return;
        if (data.async_pending && !batchHeld) {
            settle(ref, 'disconnected');
        } else if (data.async_pending) {
            awaiting.delete(ref);
            guesses.forEach((guess: any) => clearTimeout(guess.timer));
            awaiting.set(data.async_batch, guesses);
        } else {
            settle(ref, data.source === 'refusal' ? 'error' : 'ok');
        }
    }

    /** Undo writes whose event never went out (a chain without a push, a dropped event). */
    function release(guesses: any) {
        guesses?.forEach((guess: any) => { if (!guess.sent) finish(guess, 'cancelled'); });
    }

    window.addEventListener('djust:before-navigate', () => { pageEpoch += 1; });
    window.djust._localBindings = {
        sync, capture, captureMorph, write, claim, track, hold, settle, answered, release,
        optimisticInsert, optimisticRemove, detachListGuesses, reattachListGuesses,
        drop: (params: Params) => release(claims.get(params)),
        claimed: (params: Params) => claims.has(params),
    };
})();
