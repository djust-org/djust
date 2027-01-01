// Shared types of the djust browser client (#4526).
//
// These files declare no import or export of their own, so what they declare is
// visible in every module of src/. Nothing here reaches the browser.

/** A value sent to or received from the server. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Json = any;

/** Event params, mount params and other string-keyed payloads. */
type Params = Record<string, Json>;

/** One VDOM patch from the server. `type` names the operation. */
interface Patch {
    type: string;
    /** Index path from the root (fallback when `d` does not resolve). */
    path?: number[];
    /** `dj-id` of the target. */
    d?: string | null;
    [key: string]: Json;
}

/** A frame received from the server on any transport. */
interface ServerFrame {
    type?: string;
    view?: string;
    view_id?: string;
    target_id?: string;
    html?: string;
    patches?: Patch[];
    version?: number;
    ref?: any;
    source?: string;
    [key: string]: Json;
}

/** The dirty subtrees a DOM update touched; null means "scan everything". */
type ChangeSet = any;

/** An element that may be a form control: the control-only properties are optional. */
type FormField = HTMLElement & {
    value?: any;
    checked?: boolean;
    disabled?: boolean;
    readOnly?: boolean;
    multiple?: boolean;
    name?: string;
    type?: string;
    form?: HTMLFormElement | null;
    files?: FileList | null;
    options?: HTMLOptionsCollection;
    selectedOptions?: HTMLCollectionOf<HTMLOptionElement>;
    selectionStart?: number | null;
    selectionEnd?: number | null;
    setSelectionRange?: (start: number, end: number) => void;
};

/** A node whose subtree a scan covers. */
type Root = Document | HTMLElement | DocumentFragment;

/** The socket transports. Code that serves both takes this type. */
type Transport = import('../03-websocket.ts').LiveViewWebSocket | import('../03b-sse.ts').LiveViewSSE;

/** Whatever a pending event belongs to: a transport, or the HTTP fallback's own record. */
type EventOwner = Transport | Params;

// djust pages are HTML, so a query is typed as returning an HTMLElement rather
// than the lib's Element. An SVG match is the exception: check before using an
// HTML-only property such as `dataset` or `style` on one.
interface ParentNode {
    querySelector<K extends keyof HTMLElementTagNameMap>(selectors: K): HTMLElementTagNameMap[K] | null;
    querySelector<E extends Element = HTMLElement>(selectors: string): E | null;
    querySelectorAll<K extends keyof HTMLElementTagNameMap>(selectors: K): NodeListOf<HTMLElementTagNameMap[K]>;
    querySelectorAll<E extends Element = HTMLElement>(selectors: string): NodeListOf<E>;
}

/** Bookkeeping the client keeps on the elements it has bound. */
interface HTMLElement {
    __djVirtualItems?: any;
    _djDropBound?: any;
    _djDropBoundKey?: any;
    _djDropHandlers?: any;
    _djStickyAtBottom?: any;
    _djUploadBound?: any;
    _djUploadBoundKey?: any;
    _djUploadChangeHandler?: any;
    _djustDelegateAbort?: any;
    _djustHookBody?: any;
    _djustHookId?: any;
    _djustModelAttrCount?: any;
    _djustModelBound?: any;
    _djustModelBoundKey?: any;
    _djustModelEventTypes?: any;
    _djustModelHandler?: any;
    _djustModelSource?: any;
    _djustModelSourceValue?: any;
    _djustPollBoundKey?: any;
    _djustPollIntervalId?: any;
    _djustPollVisibilityHandler?: any;
    _djustScopedListeners?: any;
}

interface Element {
    closest<K extends keyof HTMLElementTagNameMap>(selector: K): HTMLElementTagNameMap[K] | null;
    closest<E extends Element = HTMLElement>(selectors: string): E | null;
}

interface Navigator {
    /** Network Information API, Chromium only. */
    connection?: { saveData?: boolean; effectiveType?: string };
}

interface Window {
    /** Legacy clipboard access; `event.clipboardData` is preferred. */
    clipboardData?: DataTransfer;
    djust: DjustClient;
    djLog: (...args: unknown[]) => void;
    djustDebug?: boolean;
    djustInitialized?: boolean;
    _djustClientLoaded?: boolean;
    DEBUG_MODE?: boolean;
    DjustHooks?: Record<string, Json>;
    DJUST_USE_WEBSOCKET?: boolean;
    DJUST_USE_MOUNT_BATCH?: boolean;
    handlerMetadata?: Json;
    djustAudio?: Json;
    djustAllowedTags?: Set<string>;
    djustReinit?: () => void;
    djustDebugPanel?: Json;
    djustComponents?: Json;
    djustErrorOverlay?: Json;
    djustTheme?: Json;
    htmx?: Json;
    _lastPerformanceData?: Json;
    _lastPatchTiming?: Json;
}

// `var` is what makes a name a property of globalThis.
declare var djust: DjustClient;
declare var djustDebug: boolean | undefined;
declare var djustTheme: Json;
declare var djLog: (...args: unknown[]) => void;

/** Counters the debug panel reads. */
interface TransportStats {
    sent: number;
    received: number;
    sentBytes: number;
    receivedBytes: number;
    reconnections?: number;
    messages?: Json[];
    connectedAt?: number | null;
}

// The DOM accepts null here and the client passes it ("no timer armed").
declare function clearTimeout(id: number | null | undefined): void;
declare function clearInterval(id: number | null | undefined): void;

/** A module that sits beside the client and extends a transport. */
interface PageMountHold {
    pendingPageMount?: any;
    _pageMountTimer?: number | null;
    _resolvePageMount?: ((delivered: boolean) => void) | null;
    _beginPageMount(): void;
    waitForPageMount(): any;
    _finishPageMount(deliver: boolean): void;
}
interface Document {
    _djustComponentBehaviors?: any;
}

/** A chain of client commands (`djust.js`). */
interface JSChain {
    ops: any[];
    [command: string]: any;
}

/**
 * What is in flight and the elements that show it. 10-loading-states.ts has the
 * required members; 10b-loading-elements.ts adds the optional ones when it runs.
 */
interface LoadingManager {
    registeredElements: Map<any, any>;
    pendingEvents: Set<string>;
    pendingScopes: Map<string, Map<any, Set<any>>>;
    scopeFor(element: HTMLElement | null): Element | null;
    syncPending(): void;
    scanAndRegister(changes?: ChangeSet): void;
    startLoading(eventName: string, triggerElement: FormField | null): void;
    stopLoading(eventName: string, triggerElement: FormField | null): void;
    _scanElements?(changes?: ChangeSet): void;
    register?(element: FormField, eventName: string): void;
    applyLoadingState?(element: FormField, config: Params): void;
    hideIdle?(element: HTMLElement, config: Params): void;
    removeLoadingState?(element: FormField, config: Params): void;
}
