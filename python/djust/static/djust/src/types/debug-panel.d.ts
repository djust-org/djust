// Types of the developer panel (src/debug/).

/** Each module adds methods to the panel, so its members are open-ended. */
interface DjustDebugPanel {
    [member: string]: any;
}

interface Window {
    DjustDebugPanel: typeof DjustDebugPanel;
    /** Debug payload of the page, written by the server under DEBUG. */
    DJUST_DEBUG_INFO?: any;
    liveview?: any;
}
