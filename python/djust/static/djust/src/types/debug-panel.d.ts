// Types of the developer panel (src/debug/).

interface Window {
    DjustDebugPanel: typeof import('../debug/00-panel-core.ts').DjustDebugPanel;
    /** Debug payload of the page, written by the server under DEBUG. */
    DJUST_DEBUG_INFO?: any;
    liveview?: any;
}
