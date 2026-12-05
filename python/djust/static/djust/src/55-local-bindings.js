// ADR-045: app-authored local state and presentation-only bindings.
(function () {
    const scopeSelector = '[data-dj-local]';
    const bindingSelector = '[data-dj-local-bind]';
    const mountSelector = '[dj-view],[dj-root],[data-djust-embedded],[dj-sticky-root]';
    const ignoredSelector = '[dj-update="ignore"]';
    const attributes = new Set(['hidden', 'aria-expanded', 'aria-pressed', 'aria-selected']);
    const keyPattern = /^[a-z][a-z0-9_]{0,31}$/;
    const maxBytes = 2048;
    const scopes = new WeakMap();
    const mountedScopes = new Set();
    const overlays = new Map();
    let pageEpoch = 0;

    function isBounded(raw) {
        return raw.length <= maxBytes && new Blob([raw]).size <= maxBytes;
    }

    function parseObject(raw) {
        if (!raw || !isBounded(raw)) return null;
        try {
            const parsed = JSON.parse(raw);
            return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
        } catch (_) {
            return null;
        }
    }

    function readScope(element) {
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
        const scope = { raw, mount, view, epoch, seed, values: new Map(seed), byKey: new Map() };
        scopes.set(element, scope);
        mountedScopes.add(element);
        return seed ? scope : null;
    }

    function ownerOf(element) {
        if (!element?.isConnected || element.closest(ignoredSelector)) return null;
        const owner = element.closest(scopeSelector);
        if (!owner || owner.closest(mountSelector) !== element.closest(mountSelector)) return null;
        return readScope(owner);
    }

    function compile(expression, values) {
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

    function writeAttribute(element, attribute, value) {
        if (element.getAttribute(attribute) === value) return;
        if (value === null) element.removeAttribute(attribute);
        else element.setAttribute(attribute, value);
    }

    function apply(binding) {
        const { element, attribute, scope, key, op, literal } = binding;
        const value = scope.values.get(key);
        let result = value;
        if (op === 'not') result = !value;
        else if (op === 'eq') result = value === literal;
        else if (op === 'ne') result = value !== literal;
        writeAttribute(element, attribute, attribute === 'hidden' ? (result ? '' : null) : String(result));
    }

    function syncElement(element) {
        const previous = overlays.get(element);
        const raw = element.getAttribute('data-dj-local-bind');
        const scope = raw === null ? null : ownerOf(element);
        const next = new Map();
        const object = scope && parseObject(raw);
        for (const [attribute, expression] of Object.entries(object || {})) {
            if (!attributes.has(attribute) || window.djust.isIgnoredAttr?.(element, attribute) ||
                (attribute === 'hidden' && element.hasAttribute('data-djust-activity'))) continue;
            const compiled = compile(expression, scope.values);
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

    function sync(root = document, changes = null) {
        if (!root.querySelectorAll) return;
        for (const element of overlays.keys()) {
            if (!element.isConnected || (root.contains(element) && !element.matches(bindingSelector))) {
                syncElement(element);
            }
        }
        for (const element of mountedScopes) {
            if (!element.isConnected || !element.matches(scopeSelector) || !element.closest(mountSelector) ||
                element.closest(ignoredSelector)) {
                scopes.delete(element);
                mountedScopes.delete(element);
            }
        }
        const selector = scopeSelector + ',' + bindingSelector;
        const elements = new Set();
        function collect(subtree) {
            if (subtree.matches?.(selector)) elements.add(subtree);
            subtree.querySelectorAll(selector).forEach((element) => elements.add(element));
        }
        if (changes?.scoped) {
            changes.inserted.forEach(collect);
            const ownerAttrs = ['data-dj-local', 'dj-update', 'dj-view', 'dj-root',
                'data-djust-embedded', 'dj-sticky-root'];
            changes.attrs.forEach((names, element) => {
                if (!element.isConnected) return;
                if (ownerAttrs.some((name) => names.has(name))) collect(element);
                else if (names.has('data-dj-local-bind') || names.has('dj-ignore-attrs') ||
                    names.has('data-djust-activity')) elements.add(element);
            });
        } else {
            collect(root);
        }
        for (const element of elements) {
            if (element.matches(scopeSelector)) readScope(element);
            if (element.matches(bindingSelector) || overlays.has(element)) syncElement(element);
        }
    }

    // Capture the server's value even when it happens to match the overlay.
    function capture(element, attribute, value) {
        const binding = overlays.get(element)?.get(attribute);
        if (!binding) return false;
        binding.fallback = value;
        return true;
    }

    function captureMorph(element, desired) {
        const bindings = overlays.get(element);
        if (!bindings) return null;
        for (const binding of bindings.values()) {
            binding.fallback = desired.getAttribute(binding.attribute);
        }
        return bindings;
    }

    function write(origin, args, toggle) {
        const scope = ownerOf(origin);
        if (!scope?.values.has(args.key)) return;
        const previous = scope.values.get(args.key);
        if (toggle && typeof previous !== 'boolean') return;
        const value = toggle ? !previous : args.value;
        if (typeof value !== typeof previous || value === previous) return;
        if (typeof value === 'string' && !isBounded(value)) return;
        scope.values.set(args.key, value);
        for (const binding of scope.byKey.get(args.key) || []) {
            if (ownerOf(binding.element) === scope) apply(binding);
        }
    }

    window.addEventListener('djust:before-navigate', () => { pageEpoch += 1; });
    window.djust._localBindings = { sync, capture, captureMorph, write };
})();
