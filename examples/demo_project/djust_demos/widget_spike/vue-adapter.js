import { createApp, h, inject, shallowRef } from 'vue';

const widgetBridge = Symbol('djust widget bridge');

export function useDjustWidget() {
    const bridge = inject(widgetBridge);
    if (!bridge) throw new Error('useDjustWidget requires a mounted djust widget.');
    return bridge;
}

export function vueWidget(Component) {
    return {
        mount(element, props, bridge) {
            // Vue stamps its container with data-v-app. Keep that attribute
            // inside the subtree djust skips when it hashes the DOM shape.
            const container = element.ownerDocument.createElement('div');
            const snapshot = shallowRef(props);
            const app = createApp({
                setup: () => () => h(Component, snapshot.value),
            });
            app.config.idPrefix = element.id;
            app.provide(widgetBridge, bridge);
            element.append(container);
            try {
                app.mount(container);
            } catch (error) {
                container.remove();
                throw error;
            }
            return {
                update(nextProps) { snapshot.value = nextProps; },
                destroy() {
                    try {
                        app.unmount();
                    } finally {
                        container.remove();
                    }
                },
            };
        },
    };
}
