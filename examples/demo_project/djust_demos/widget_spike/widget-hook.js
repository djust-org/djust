// Contract: mount(element, props, { emit }) returns { update(props), destroy() }.
// Props are JSON snapshots. The renderer owns only the ignored mount element.
export function createWidgetHook(registry) {
    function dispose(hook) {
        const current = hook.widgetInstance;
        if (!current) return;
        hook.widgetInstance = null;
        current.active = false;
        current.renderer.destroy();
    }

    function sync() {
        const name = this.values.widget;
        const element = this.target('mount');
        const adapter = registry.get(name);
        const current = this.widgetInstance;
        const props = this.values.props;
        const rawProps = this.el.getAttribute('dj-hook-value-props');

        if (!adapter || !element?.id || element.parentElement !== this.el ||
            element.getAttribute('dj-update') !== 'ignore' || !isRecord(props)) {
            dispose(this);
            throw new Error('[djust widget] Invalid component, props, or ignored mount.');
        }
        if (current?.name === name && current.element === element) {
            if (current.rawProps !== rawProps) {
                current.renderer.update(props);
                current.rawProps = rawProps;
            }
            return;
        }

        dispose(this);
        const instance = { name, element, rawProps, active: true };
        const emit = async (action, payload = {}) => {
            if (!instance.active) return outcome('cancelled');
            const events = this.values.events;
            if (typeof action !== 'string' || !isRecord(events) || !isRecord(payload) ||
                !Object.hasOwn(events, action)) return outcome('rejected');
            const handler = Reflect.get(events, action);
            if (typeof handler !== 'string' || !/^[a-z][a-z0-9_]*$/.test(handler)) {
                return outcome('rejected');
            }
            return this.pushEvent(handler, payload, { outcome: true });
        };
        try {
            instance.renderer = adapter.mount(element, props, { emit });
        } catch (error) {
            instance.active = false;
            throw error;
        }
        this.widgetInstance = instance;
    }

    return { mounted: sync, updated: sync, destroyed() { dispose(this); } };
}

function isRecord(value) {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function outcome(status) {
    return { status, reply: null, error: null };
}
