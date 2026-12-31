/**
 * Internal TypeScript contracts for the djust browser client runtime (#4526).
 *
 * Defines the typed boundary between:
 *   - core runtime modules (`python/djust/static/djust/src/`)
 *   - on-demand client chunks (`chunk-manifest.ts` + `window.djust._chunkScope`)
 *   - server ↔ client wire protocol frames (`DjustWireFrame`, `DjustClientMessage`)
 *   - DOM / navigation / flash / layout / HVR / lazy-fill / offline helpers
 *
 * Checked in CI and pre-commit via `npm run typecheck` (`tsc --noEmit -p tsconfig.client.json`).
 * Excluded from wheel builds via `djust/static/djust/src/` exclusion in `pyproject.toml`.
 */

export type DjustClientBundleMode = 'core' | 'full';

export type DjustChunkName =
    | 'uploads'
    | 'virtual-list'
    | 'cursor-overlay'
    | 'tutorial'
    | 'service-worker'
    | 'component-behaviors'
    | 'keyboard-nav'
    | 'error-overlay'
    | 'dj-style'
    | 'flip'
    | 'transitions'
    | 'infinite-scroll'
    | 'prefetch'
    | 'track-static'
    | 'dialog'
    | 'js-commands'
    | 'local-bindings'
    | 'lazy-hydration'
    | 'drafts'
    | 'widgets'
    | 'streaming'
    | 'child-view'
    | 'dj-mutation'
    | 'form-polish'
    | 'activity'
    | 'lazy-fill'
    | 'colocated-hooks'
    | 'audio'
    | 'sticky-scroll'
    | 'flash'
    | 'server-functions'
    | 'dj-layout';

/**
 * Exact contract of `window.djust._chunkScope` exposed by `13c-chunk-loader.js`
 * for chunks that execute outside the core bundle IIFE.
 *
 * Any chunk spec in `chunk-manifest.ts` may only bridge keys declared here —
 * adding a nonexistent binding fails `tsc --noEmit` at build/CI time (#4479).
 */
export interface DjustChunkScope {
    readonly liveViewWS: unknown;
    readonly isWSConnected: () => boolean;
    readonly slotIdFor: (el: Element | null) => string | null;
    readonly slotFrameFields: (slotId: string | null) => Record<string, unknown>;
    readonly _djustOutsideFocus: Element | null;
    readonly _destroyDetachedHooks: (node: Node) => void;
    readonly djLog: (...args: unknown[]) => void;
    readonly LiveViewWebSocket: unknown;
    readonly _scanSet: unknown;
    readonly _startHttpOnlyTransport: unknown;
    readonly djustQueryParams: unknown;
    readonly findPageViewContainer: unknown;
    readonly handleEvent: unknown;
    readonly installSlotListeners: unknown;
    readonly registerSlot: unknown;
    readonly reinitAfterDOMUpdate: unknown;
    readonly UNSAFE_KEYS: unknown;
    readonly _readControls: unknown;
    readonly _writeControl: unknown;
    readonly _warnDeadScripts: unknown;
    readonly teardownPollsIn: unknown;
}

export type DjustChunkScopeKey = keyof DjustChunkScope;

export interface DjustChunkSpec {
    readonly name: DjustChunkName;
    readonly modules: readonly string[];
    readonly bridgedScope: readonly DjustChunkScopeKey[];
}

export interface DjustMountFrame {
    readonly type: 'mount';
    readonly html?: string;
    readonly version?: number;
    readonly view_id?: string;
    readonly page_shell?: string;
    readonly has_ids?: boolean;
    readonly upload_configs?: Record<string, unknown>;
}

export interface DjustPatchOp {
    readonly type: string;
    readonly path?: readonly number[];
    readonly d?: string;
    readonly key?: string;
    readonly value?: string;
    readonly html?: string;
    readonly index?: number;
    readonly from?: number;
    readonly to?: number;
}

export interface DjustPatchFrame {
    readonly type: 'patch';
    readonly patches: readonly DjustPatchOp[];
    readonly version?: number;
    readonly view_id?: string;
    readonly ref?: string | number;
}

export interface DjustHtmlUpdateFrame {
    readonly type: 'html_update' | 'embedded_update';
    readonly html: string;
    readonly version?: number;
    readonly view_id?: string;
    readonly ref?: string | number;
}

export interface DjustRenderFrame {
    readonly type: 'render';
    readonly source?: string;
    readonly html?: string;
    readonly patches?: readonly DjustPatchOp[];
    readonly version?: number;
    readonly view_id?: string;
    readonly ref?: string | number;
    readonly page_shell?: string;
}

export interface DjustErrorFrame {
    readonly type: 'error';
    readonly error?: string;
    readonly code?: string;
    readonly transient?: boolean;
    readonly view?: string;
    readonly target_id?: string;
    readonly validation_details?: Record<string, unknown>;
}

export interface DjustLayoutPayload {
    readonly path?: string | null;
    readonly html?: string;
}

export interface DjustHvrPayload {
    readonly view?: string;
    readonly version?: number;
    readonly file?: string;
}

export type DjustFlashLevel = 'info' | 'success' | 'warning' | 'error' | (string & {});

export type DjustFlashPayload =
    | { readonly action: 'clear'; readonly level?: DjustFlashLevel }
    | { readonly action: 'put'; readonly level: DjustFlashLevel; readonly message: string };

export type DjustPageMetadataPayload =
    | { readonly action: 'title'; readonly value: string }
    | { readonly action: 'meta'; readonly name: string; readonly content: string };

export type DjustWireFrame =
    | DjustMountFrame
    | DjustPatchFrame
    | DjustHtmlUpdateFrame
    | DjustRenderFrame
    | DjustErrorFrame
    | { readonly type: 'noop'; readonly ref?: string | number; readonly version?: number }
    | { readonly type: 'navigate'; readonly to: string; readonly replace?: boolean }
    | { readonly type: 'sticky_hold'; readonly views: readonly string[] }
    | { readonly type: 'push_event'; readonly event: string; readonly payload?: unknown }
    | { readonly type: 'layout'; readonly path?: string | null; readonly html?: string }
    | { readonly type: 'hvr-applied'; readonly view?: string; readonly version?: number; readonly file?: string }
    | { readonly type: 'pong' }
    | { readonly type: 'reload'; readonly file?: string };

export interface DjustServerFunctionError extends Error {
    code?: string;
    status?: number;
    details?: unknown;
}

export interface DjustServerFunctionResponse {
    readonly result?: unknown;
    readonly message?: string;
    readonly error?: string;
    readonly details?: unknown;
}

export interface DjustFlashApi {
    handleFlash: (data: DjustFlashPayload) => void;
    show: (level: DjustFlashLevel, message: string) => void;
    clear: (level?: DjustFlashLevel) => void;
    dismiss: (el: Element | null) => void;
}

export interface DjustPageLoadingApi {
    start: () => void;
    finish: () => void;
    enabled: boolean;
}

export interface DjustPageMetadataApi {
    handlePageMetadata: (data: DjustPageMetadataPayload) => void;
}

export interface DjustStickyScrollElement extends HTMLElement {
    _djStickyAtBottom?: boolean;
}

export interface DjustStickyScrollApi {
    _installDjStickyScrollFor: (el: Element) => void;
    _tearDownDjStickyScroll: (el: Element) => void;
    _isAtBottom: (el: Element) => boolean;
}

export interface DjustLayoutApi {
    applyLayout: (payload: DjustLayoutPayload | null | undefined) => void;
    _findRoot: (scope: ParentNode) => Element | null;
}

export interface DjustDialogApi {
    _syncDialogState: (el: Element) => void;
    _syncAllDialogs: (root?: ParentNode) => void;
    _installCloseListenerOnce: (el: HTMLDialogElement) => void;
    _reopenIfStillOpen: (el: HTMLDialogElement) => void;
}

export interface DjustHvrApi {
    showIndicator: (data: DjustHvrPayload | null | undefined) => void;
}

export interface DjustInternalNamespace {
    apiPrefix?: string;
    ssePrefix?: string;
    wsPath?: string;
    apiUrl: (path: string) => string;
    sseUrl: (path: string) => string;
    csrfToken: () => string;
    _clientBundle?: DjustClientBundleMode;
    _chunkScope?: Readonly<DjustChunkScope>;
    _chunkShouldRun?: (name: DjustChunkName) => boolean;
    _chunkReady?: (name: DjustChunkName) => void;
    _exposeChunkScope?: () => void;
    _warnDeadScripts?: (root: ParentNode | Node) => void;
    _fullPageLoad: () => void;
    safeNavigationTarget: (value: unknown) => string | null;
    fallBackToFullLoadOnShellChange: (frame: { type?: string; page_shell?: unknown } | null | undefined) => boolean;
    isIgnoredAttr: (el: Element | null | undefined, attrName: string) => boolean;
    flash: DjustFlashApi;
    pageLoading: DjustPageLoadingApi;
    pageMetadata: DjustPageMetadataApi;
    djStickyScroll: DjustStickyScrollApi;
    djLayout: DjustLayoutApi;
    djDialog: DjustDialogApi;
    hvr: DjustHvrApi;
    handleEvent?: (eventName: string, params?: Record<string, unknown>) => unknown;
    _strictBinding?: (
        el: Element,
        eventName: string,
        params: Record<string, unknown>,
        extra: unknown[],
        owner: unknown,
        isDirect: boolean,
    ) => Record<string, unknown> | false;
    call: (viewSlug: string, funcName: string, params?: Record<string, unknown>) => Promise<unknown>;
    lazyFill: (slotId: string) => void;
    _syncOfflineIndicators: (scope?: ParentNode | Element | null) => void;
}

export interface DjustSaveStatusErrorDetail {
    readonly code?: string;
    readonly transient?: boolean;
    readonly view?: string;
    readonly target_id?: string;
    readonly error?: string;
}

declare global {
    interface Window {
        _djustClientLoaded?: boolean;
        djustDebug?: boolean;
        djustReinit?: () => void;
        djust: DjustInternalNamespace & Record<string, unknown>;
    }
    var djustDebug: boolean | undefined;
    var djust: (DjustInternalNamespace & Record<string, unknown>) | undefined;
}
