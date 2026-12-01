(() => {
    "use strict";

    const scopeSelector = "[data-dj-local]";
    const bindingSelector = "[data-dj-local-bind]";
    const viewSelector = "[dj-view], [dj-root]";
    const ownedAttrs = new Set(["hidden", "aria-selected", "aria-expanded", "aria-pressed"]);
    const scopes = new WeakMap();

    function readObject(source) {
        if (!source || new TextEncoder().encode(source).length > 2048) return null;
        try {
            const value = JSON.parse(source);
            return value && typeof value === "object" && !Array.isArray(value) ? value : null;
        } catch {
            return null;
        }
    }

    function scopeValues(scope) {
        const source = scope.getAttribute("data-dj-local");
        const previous = scopes.get(scope);
        if (previous?.source === source) return previous.values;
        const declaration = readObject(source);
        const entries = Object.entries(declaration ?? {});
        const valid = declaration && entries.length <= 16 && entries.every(([key, value]) =>
            /^[a-z][a-z0-9_]{0,31}$/.test(key) && ["boolean", "string"].includes(typeof value)
        );
        if (!valid) {
            scopes.delete(scope);
            return null;
        }
        const initial = new Map(entries);
        const same = previous?.initial.size === initial.size &&
            entries.every(([key, value]) => previous.initial.get(key) === value);
        const values = same ? previous.values : new Map(entries);
        scopes.set(scope, {source, initial, values});
        return values;
    }

    function derive(expression, values) {
        if (typeof expression === "string") {
            const value = values.get(expression);
            return typeof value === "boolean" ? value : null;
        }
        if (!Array.isArray(expression)) return null;
        const [operator, key, operand] = expression;
        const value = values.get(key);
        if (operator === "not" && expression.length === 2 && typeof value === "boolean") {
            return !value;
        }
        if (expression.length !== 3 || typeof value !== "string" || typeof operand !== "string") {
            return null;
        }
        if (operator === "eq") return value === operand;
        if (operator === "ne") return value !== operand;
        return null;
    }

    function ownerOf(element) {
        const scope = element.closest(scopeSelector);
        if (scope && element.closest(viewSelector) === scope.closest(viewSelector) &&
                !element.closest('[dj-update="ignore"]')) return scope;
        return null;
    }

    function applyBindings(scope, values) {
        for (const element of scope.querySelectorAll(bindingSelector)) {
            if (ownerOf(element) !== scope) continue;
            const bindings = readObject(element.getAttribute("data-dj-local-bind"));
            for (const [name, expression] of Object.entries(bindings ?? {})) {
                if (!ownedAttrs.has(name) || window.djust.isIgnoredAttr?.(element, name)) continue;
                if (name === "hidden" && element.hasAttribute("data-djust-activity")) continue;
                const result = derive(expression, values);
                if (result === null) continue;
                if (name === "hidden") element.toggleAttribute(name, result);
                else element.setAttribute(name, String(result));
            }
        }
    }

    function setLocal(_targets, {key, value}, origin) {
        const scope = ownerOf(origin);
        if (!scope) return;
        const values = scopeValues(scope);
        if (!values?.has(key) || typeof value !== typeof values.get(key) ||
                new TextEncoder().encode(String(value)).length > 2048) return;
        values.set(key, value);
        applyBindings(scope, values);
    }

    // Both variants use the same keyboard and roving-focus behavior.
    function syncTabStops(list) {
        for (const tab of list.querySelectorAll('[role="tab"]')) {
            tab.tabIndex = tab.getAttribute("aria-selected") === "true" ? 0 : -1;
        }
    }

    function keydown(event) {
        const current = event.target.closest('[role="tab"]');
        if (!current || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
        const tabs = Array.from(event.currentTarget.querySelectorAll('[role="tab"]'));
        const index = tabs.indexOf(current);
        let next;
        if (event.key === "ArrowRight") next = tabs[(index + 1) % tabs.length];
        else if (event.key === "ArrowLeft") next = tabs[(index - 1 + tabs.length) % tabs.length];
        else if (event.key === "Home") next = tabs[0];
        else if (event.key === "End") next = tabs.at(-1);
        else return;
        event.preventDefault();
        next.focus();
        next.click();
    }

    document.addEventListener("DOMContentLoaded", () => {
        window.djust.commands.register("adr045_set_local", setLocal);
        window.DjustHooks ??= {};
        window.DjustHooks.Adr045Tabs = {
            mounted() {
                this.list = this.el.querySelector('[role="tablist"]');
                this.list.addEventListener("keydown", keydown);
                this.tabStops = new MutationObserver(() => syncTabStops(this.list));
                this.tabStops.observe(this.list, {subtree: true, attributeFilter: ["aria-selected"]});
                this.updated();
            },
            updated() {
                const values = scopeValues(this.el);
                if (values) applyBindings(this.el, values);
                syncTabStops(this.list);
            },
            destroyed() {
                this.tabStops.disconnect();
                this.list.removeEventListener("keydown", keydown);
                scopes.delete(this.el);
            },
        };
    }, {once: true});
})();
