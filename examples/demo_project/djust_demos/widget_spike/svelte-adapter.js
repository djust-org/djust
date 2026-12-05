import { getContext, mount, unmount } from 'svelte';
import { writable } from 'svelte/store';
import WidgetHost from './WidgetHost.svelte';

const widgetBridge = Symbol('djust widget bridge');

export function useDjustWidget() {
    const bridge = getContext(widgetBridge);
    if (!bridge) throw new Error('useDjustWidget requires a mounted djust widget.');
    return bridge;
}

export function svelteWidget(Component) {
    return {
        mount(element, props, bridge) {
            const snapshots = writable(props);
            const instance = mount(WidgetHost, {
                target: element,
                props: { Component, snapshots },
                context: new Map([[widgetBridge, bridge]]),
            });
            return {
                update: snapshots.set,
                destroy() {
                    void unmount(instance).catch((error) => globalThis.reportError(error));
                },
            };
        },
    };
}
