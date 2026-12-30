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
    let pageEpoch = 0;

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

    /**
     * End one optimistic write. Its layer is removed either way. Answered
     * (`ok`), the key takes the value the server declares, which the answer's
     * DOM change has already updated; otherwise the value from before the guess
     * shows again. A newer guess for the key stays on top in both cases; an
     * older one ends with an answer, which is newer than it.
     */
    function finish(guess: any, status: string) {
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
    function answered(data: ServerFrame, batchHeld: any) {
        const guesses = awaiting.get(data.ref);
        if (!guesses) return;
        if (data.async_pending && !batchHeld) {
            settle(data.ref, 'disconnected');
        } else if (data.async_pending) {
            awaiting.delete(data.ref);
            guesses.forEach((guess: any) => clearTimeout(guess.timer));
            awaiting.set(data.async_batch, guesses);
        } else {
            settle(data.ref, data.source === 'refusal' ? 'error' : 'ok');
        }
    }

    /** Undo writes whose event never went out (a chain without a push, a dropped event). */
    function release(guesses: any) {
        guesses?.forEach((guess: any) => { if (!guess.sent) finish(guess, 'cancelled'); });
    }

    window.addEventListener('djust:before-navigate', () => { pageEpoch += 1; });
    window.djust._localBindings = {
        sync, capture, captureMorph, write, claim, track, settle, answered, release,
        drop: (params: Params) => release(claims.get(params)),
        claimed: (params: Params) => claims.has(params),
    };
})();
