import { createContext, createElement, useContext } from 'react';
import { createRoot } from 'react-dom/client';

const WidgetContext = createContext(null);

export function useDjustWidget() {
    const bridge = useContext(WidgetContext);
    if (!bridge) throw new Error('useDjustWidget requires a mounted djust widget.');
    return bridge;
}

export function reactWidget(Component) {
    return {
        mount(element, props, bridge) {
            const root = createRoot(element, { identifierPrefix: element.id + '-' });
            function update(nextProps) {
                root.render(createElement(
                    WidgetContext.Provider, { value: bridge }, createElement(Component, nextProps),
                ));
            }
            try {
                update(props);
            } catch (error) {
                root.unmount();
                throw error;
            }
            return { update, destroy: () => root.unmount() };
        },
    };
}
