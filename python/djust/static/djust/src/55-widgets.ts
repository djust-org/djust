// Widget adapters own the contents of an ignored child. Their mount method
// returns update(props) and destroy(). The outer wrapper remains LiveView DOM.
(function () {
    const registry = new Map();
    const loads = new Map();
    const namePattern = /^[a-z][a-z0-9_-]{0,63}$/;
    const handlerPattern = /^[a-z][a-z0-9_]{0,63}$/;

    function register(name: string, adapter: any) {
        if (typeof name !== 'string' || !namePattern.test(name) ||
            typeof adapter?.mount !== 'function') {
            throw new TypeError('[djust widget] register requires a name and a mount method.');
        }
        if (registry.has(name)) throw new Error('[djust widget] A widget is already registered under that name.');
        registry.set(name, adapter);
    }

    function isRecord(value: any) {
        return value !== null && typeof value === 'object' && !Array.isArray(value);
    }

    function outcome(status: string) {
        return { status, reply: null, error: null };
    }

    function setStatus(hook: any, status: string) {
        const attribute = 'data-dj-widget-status';
        if (hook.el.getAttribute(attribute) !== status) hook.el.setAttribute(attribute, status);
    }

    function dispose(hook: any) {
        hook.widgetPending = null;
        const current = hook.widgetInstance;
        if (!current) return;
        hook.widgetInstance = null;
        current.active = false;
        current.renderer.destroy();
    }

    function reportFailure(hook: any, element: HTMLElement) {
        setStatus(hook, 'error');
        if (element?.parentElement === hook.el && element.getAttribute('dj-update') === 'ignore') {
            element.textContent = 'This widget is unavailable.';
        }
    }

    function waitForAdapter(hook: any, name: string, element: HTMLElement) {
        const previous = hook.widgetPending;
        if (previous?.name === name && previous.element === element) {
            setStatus(hook, previous.failed ? 'error' : 'loading');
            return;
        }
        const pending: Params = { name, element };
        hook.widgetPending = pending;
        setStatus(hook, 'loading');
        if (!loads.has(name)) {
            loads.set(name, window.djust._loadWidgetAsset(name).then(() => {
                if (!registry.has(name)) throw new Error('[djust widget] The asset did not register its widget.');
            }));
        }
        loads.get(name).then(() => {
            if (hook.widgetPending !== pending || !hook.el.isConnected) return;
            hook.widgetPending = null;
            sync.call(hook);
        }).catch(() => {
            if (hook.widgetPending !== pending || !hook.el.isConnected) return;
            // Retain the failed request on this mount. Other LiveView updates
            // must not continuously retry a missing or blocked asset.
            pending.failed = true;
            reportFailure(hook, element);
        });
    }

    function sync(this: any) {
        const name = this.values.widget;
        const element = this.target('mount');
        const current = this.widgetInstance;
        const rawProps = this.el.getAttribute('dj-hook-value-props');
        if (typeof name !== 'string' || !namePattern.test(name) || !element?.id ||
            element.parentElement !== this.el || element.getAttribute('dj-update') !== 'ignore') {
            dispose(this);
            reportFailure(this, element);
            return;
        }
        if (current?.name === name && current.element === element && current.rawProps === rawProps) {
            setStatus(this, 'ready');
            return;
        }
        const props = this.values.props;
        if (!isRecord(props)) {
            dispose(this);
            reportFailure(this, element);
            return;
        }
        if (current?.name === name && current.element === element) {
            current.renderer.update(props);
            current.rawProps = rawProps;
            setStatus(this, 'ready');
            return;
        }
        if (current) dispose(this);
        const adapter = registry.get(name);
        if (!adapter) {
            waitForAdapter(this, name, element);
            return;
        }

        this.widgetPending = null;
        const instance: Params = { name, element, rawProps, active: true };
        const emit = async (action: any, payload = {}) => {
            if (!instance.active || !this.el.isConnected) return outcome('cancelled');
            const events = this.values.events;
            if (typeof action !== 'string' || !isRecord(events) || !isRecord(payload) ||
                !Object.hasOwn(events, action)) return outcome('rejected');
            const handler = Reflect.get(events, action);
            if (typeof handler !== 'string' || !handlerPattern.test(handler)) return outcome('rejected');
            return this.pushEvent(handler, payload, { outcome: true });
        };
        try {
            element.replaceChildren();
            instance.renderer = adapter.mount(element, props, { emit });
            if (typeof instance.renderer?.update !== 'function' ||
                typeof instance.renderer?.destroy !== 'function') {
                throw new TypeError('[djust widget] mount must return update and destroy methods.');
            }
            this.widgetInstance = instance;
            setStatus(this, 'ready');
        } catch (error) {
            instance.active = false;
            reportFailure(this, element);
            console.error('[djust widget] Mount failed:', error);
        }
    }

    window.djust.widgets = Object.freeze({ register });
    window.djust.hooks ||= {};
    window.djust.hooks.DjustWidget = { mounted: sync, updated: sync, destroyed(this: any) { dispose(this); } };
})();
