import { UNSAFE_KEYS, djustQueryParams } from './00b-core-constants.ts';
import { _djustTurboSwapping } from './01-dom-helpers-turbo.ts';
import { isWSConnected } from './02-response-handler.ts';
import {
    LiveViewWebSocket,
    _warnDeadScripts,
    findPageViewContainer,
    liveViewWS,
    setLiveViewWS,
} from './03-websocket.ts';
import { teardownEventTransport } from './05-handler-rate-limit.ts';
import { _readControls, _writeControl } from './07-form-data.ts';
import { _changedMatches, _scanSet, reinitAfterDOMUpdate } from './09-event-binding.ts';
import { globalLoadingManager } from './10-loading-states.ts';
import { handleEvent } from './11-event-handler.ts';
import { replaceContainerHtml, teardownPollsIn } from './12-vdom-patch.ts';
import { installSlotListeners, markSlotOf, registerSlot, slotFrameFields, slotIdFor } from './13b-view-slots.ts';
import { _startHttpOnlyTransport } from './14-init.ts';

// ============================================================================
// Client chunks (#4007): load optional feature modules only when used
// ============================================================================
//
// The auto-injected client is the CORE bundle (client-core.min.js). The
// optional modules are built as separate chunk files under
// static/djust/chunks/ by scripts/build-client.sh, and this module loads one
// only when the page needs it:
//
//   uploads              [dj-upload], [dj-upload-drop], or a mount that
//                        declares uploads (upload_configs)
//   virtual-list         [dj-virtual]
//   cursor-overlay       [dj-hook="CursorOverlay"]
//   tutorial             #dj-tutorial-bubble ({% tutorial_bubble %})
//   service-worker       a service worker controls the page, or the app calls
//                        djust.registerServiceWorker() (includes state-snapshot)
//   component-behaviors  a djust.components widget (.rich-select, .combobox,
//                        .kanban, ...: see 53-component-behaviors.ts)
//   keyboard-nav         [role="dialog"], [role="tablist"], .dj-modal,
//                        .dj-accordion, .dj-dropdown, .dj-dropdown-menu
//   error-overlay        window.DEBUG_MODE (Django DEBUG); never in production
//                        (includes HVR dev toast)
//   dj-style             <meta name="djust-styles" content="attrs"> in the
//                        head (DJUST_CONFIG csp_strict)
//   flip                 [dj-flip]
//   transitions          [dj-transition], [dj-remove], [dj-transition-group]
//   infinite-scroll      [dj-viewport-top], [dj-viewport-bottom]
//   prefetch             a[dj-prefetch], or a service worker controls the page
//   track-static         [dj-track-static]
//   dialog               dialog[dj-dialog]
//   js-commands          [dj-click^="[["], [dj-submit^="[["], djust.js.* chain, djust.commands,
//                        or a server-pushed djust:exec event
//   local-bindings       [data-dj-local], [data-dj-local-bind], or a command
//                        chain with an optimistic_* op
//   lazy-hydration       [dj-view][dj-lazy] (or htmx:load of a lazy view)
//   drafts               [data-draft-enabled], [data-draft="true"],
//                        [data-draft-clear], or djust:draft-clear push event
//   widgets              [dj-hook="DjustWidget"] or djust.widgets.register()
//   streaming            [dj-stream] or a server stream frame
//   child-view           [data-djust-embedded], [dj-sticky-view],
//                        [dj-sticky-slot], or a child/sticky update frame
//   dj-mutation          [dj-mutation]
//   form-polish          form[dj-no-submit], form[dj-trigger-action], or
//                        djust:trigger-submit push event
//   activity             [data-djust-activity]
//   lazy-fill            dj-lazy-slot, template[id^="djl-fill-"], or
//                        djust.lazyFill()
//   colocated-hooks      script[type="djust/hook"]
//   audio                [dj-audio]
//   sticky-scroll        [dj-sticky-scroll]
//   flash                #dj-flash-container
//   server-functions     djust.call()
//   dj-layout            a server layout frame (LayoutMixin.set_layout)
//   offline-queue        [dj-offline-queue]
//   hooks                [dj-hook]
//   model-binding        [dj-model], .lazy, .debounce, .debounce-N
//   loading-states       [dj-loading], .disable, .show, .hide, .class, .for
//   navigation           [dj-patch], [dj-navigate], [hx-boost]; links on a page
//                        with auto_navigate on; an entry djust pushed in the
//                        history; a live_patch / live_redirect from the server;
//                        the back and forward buttons
//
// The SSE transport (03b-sse.ts) stays in core: see
// docs/website/guides/client-bundle.md, "What stays in core".
//
// djustInit() (14-init.ts) scans the document, loads the chunks it needs and
// only then binds and connects, so a page that uses a chunk behaves exactly as
// it did with the single bundle. A page that uses none loads none.
//
// Each chunk is a <script> carrying the CSP nonce of the client's own script
// tag. Its URL comes from the tag's data-djust-chunks map (static() URLs,
// hashed under ManifestStaticFilesStorage) or, without one, sits next to the
// client script under chunks/.
//
// The full bundle (client.js / client.min.js, or DJUST_CONFIG
// ['client_bundle'] = 'full') contains every module and loads nothing.
// window.djust._clientBundle says which one is running; it is set by the build
// at the end of the bundle, so it is undefined while modules evaluate and
// 'core' / 'full' by the time djustInit() runs. Undefined (src modules
// concatenated by hand, as some tests do) behaves as the full bundle.

const _DJUST_CHUNK_SELECTORS: Params = {
    'uploads': '[dj-upload],[dj-upload-drop]',
    'virtual-list': '[dj-virtual]',
    'cursor-overlay': '[dj-hook="CursorOverlay"]',
    'tutorial': '#dj-tutorial-bubble',
    // The widgets 53-component-behaviors.ts serves (its header lists them).
    'component-behaviors': '.rich-select,.combobox,.dj-theme-toggle,.popover-wrapper,' +
        '.dj-popconfirm-wrapper,.collapsible,.ctx-wrapper,.code-block-copy,.dropzone,' +
        '.kanban,.rte,.multi-select,.split-pane',
    'keyboard-nav': '[role="dialog"],.dj-modal,[role="tablist"],.dj-accordion,' +
        '.dj-dropdown,.dj-dropdown-menu',
    'flip': '[dj-flip]',
    'transitions': '[dj-transition],[dj-remove],[dj-transition-group]',
    'infinite-scroll': '[dj-viewport-top],[dj-viewport-bottom]',
    'prefetch': 'a[dj-prefetch]',
    'track-static': '[dj-track-static]',
    'dialog': 'dialog[dj-dialog]',
    // #4519: remaining optional feature modules trimmed from client-core.
    'js-commands': '[dj-click^="[["],[dj-submit^="[["]',
    'local-bindings': '[data-dj-local],[data-dj-local-bind],' +
        '[dj-click^="[["][dj-click*="optimistic_"],[dj-submit^="[["][dj-submit*="optimistic_"]',
    'lazy-hydration': '[dj-view][dj-lazy]',
    'drafts': '[data-draft-enabled],[data-draft="true"],[data-draft-clear]',
    'widgets': '[dj-hook="DjustWidget"]',
    'streaming': '[dj-stream]',
    'child-view': '[data-djust-embedded],[dj-sticky-view],[dj-sticky-slot]',
    'dj-mutation': '[dj-mutation]',
    'form-polish': 'form[dj-no-submit],form[dj-trigger-action]',
    'activity': '[data-djust-activity]',
    'lazy-fill': 'dj-lazy-slot,template[id^="djl-fill-"]',
    'colocated-hooks': 'script[type="djust/hook"]',
    'audio': '[dj-audio]',
    'sticky-scroll': '[dj-sticky-scroll]',
    'flash': '#dj-flash-container',
    // #4531
    'offline-queue': '[dj-offline-queue]',
    // #4526
    'hooks': '[dj-hook]',
    // and dj-model.debounce-N: see _djustHasNumberedModel().
    'model-binding': '[dj-model],[dj-model\\.lazy],[dj-model\\.debounce]',
    'loading-states': '[dj-loading],[dj-loading\\.disable],[dj-loading\\.show],' +
        '[dj-loading\\.hide],[dj-loading\\.class],[dj-loading\\.for]',
    'navigation': '[dj-patch],[dj-navigate],[hx-boost],[data-hx-boost]',
};

// dj-model.debounce-300 has its number in the attribute name, which no
// selector can match: look at the names on the elements 20-model-binding.ts
// considers for it.
const _DJUST_MODEL_CONTROLS = 'input,textarea,select,[contenteditable]';
function _djustHasNumberedModel(scope: Root, changes?: ChangeSet) {
    const els: any[] = changes ? _changedMatches(changes, _DJUST_MODEL_CONTROLS)
        : [scope, ...Array.from(scope.querySelectorAll ? scope.querySelectorAll(_DJUST_MODEL_CONTROLS) : [])];
    return els.some(function (el) {
        return el.getAttributeNames && el.getAttributeNames().some(function (n: string) {
            return n.startsWith('dj-model.debounce');
        });
    });
}

function _djustSwControlled() {
    return typeof navigator !== 'undefined' && !!navigator.serviceWorker &&
        !!navigator.serviceWorker.controller;
}

// Chunks a page needs for a reason other than an element: checked at every
// scan (init, TurboNav swap, patch), whatever the scanned subtree.
const _DJUST_CHUNK_PAGE_TRIGGERS: Params = {
    'service-worker': _djustSwControlled,
    // The hover layer of 22-prefetch.ts posts to the controlling worker.
    'prefetch': _djustSwControlled,
    // The persistent overlay only renders under DEBUG (set by the server).
    'error-overlay': function () { return window.DEBUG_MODE === true; },
    // 54-dj-style.ts reads the server-rendered head once.
    'dj-style': function () {
        return !!(document.head &&
            document.head.querySelector('meta[name="djust-styles"][content="attrs"]'));
    },
    // Plain links navigate under auto_navigate. A page reloaded on an entry
    // that djust pushed has djust entries behind it.
    'navigation': function () {
        return !!(window.history.state && window.history.state.djust) ||
            !!(document.querySelector('meta[name="djust-auto-navigate"][content="1"]') &&
                document.querySelector('a[href]'));
    },
};

function _djustIsChunkName(name: string) {
    return Object.prototype.hasOwnProperty.call(_DJUST_CHUNK_READY, name);
}

// Captured while this bundle executes; null when it was evaluated, not loaded.
const _djustClientScript = document.currentScript || null;
const _djustChunkLoaded: Params = {};
const _djustChunkPromises: Params = {};
// A chunk that failed (error or timeout) is not requested again by the
// page scans, and its failure is reported once.
const _djustChunkFailed: Params = {};
// A request that neither loads nor errors must not hold back init for good.
const _DJUST_CHUNK_TIMEOUT_MS = 10000;

function _djustReportChunkFailure(name: string, err: any) {
    // eslint-disable-next-line security/detect-object-injection
    if (_djustChunkFailed[name]) return;
    // eslint-disable-next-line security/detect-object-injection
    _djustChunkFailed[name] = true;
    console.error(err && err.message ? err.message : err);
}

function _djustClientNonce() {
    const own = _djustClientScript;
    // Browsers hide the nonce attribute after load: read the property first.
    if (own && (own.nonce || own.getAttribute('nonce'))) {
        return own.nonce || own.getAttribute('nonce');
    }
    const any = document.querySelector('script[nonce]');
    return any ? (any.nonce || any.getAttribute('nonce') || '') : '';
}

// A chunk URL from data-djust-chunks loads only from the origin that served
// the client script itself (static() may point at a CDN), over http(s).
// Anything else resolves to null and the chunk is reported as unloadable.
function _djustSameOriginScriptUrl(url: string, own: any) {
    try {
        const base = own.src || window.location.href;
        const resolved = new URL(url, base);
        const expected = new URL(base).origin;
        if ((resolved.protocol === 'https:' || resolved.protocol === 'http:') &&
            resolved.origin === expected) {
            return resolved.href;
        }
    } catch (_e) {
        if (globalThis.djustDebug) console.log('[djust] bad chunk URL', _e);
    }
    return null;
}

function _djustChunkUrl(name: string) {
    const own = _djustClientScript ||
        document.querySelector('script[src*="djust/client-core"]');
    if (!own) return null;
    const mapAttr = own.getAttribute('data-djust-chunks');
    if (mapAttr) {
        try {
            const map = JSON.parse(mapAttr);
            // `name` is one of the fixed chunk names, never page input.
            // eslint-disable-next-line security/detect-object-injection
            const url = map && Object.prototype.hasOwnProperty.call(map, name) ? map[name] : null;
            if (typeof url === 'string') {
                return _djustSameOriginScriptUrl(url, own);
            }
        } catch (_e) {
            if (globalThis.djustDebug) console.log('[djust] unreadable data-djust-chunks', _e);
        }
    }
    if (!(own as HTMLScriptElement).src) return null;
    const minified = /\.min\.[^/]*$/.test(new URL((own as HTMLScriptElement).src).pathname);
    return new URL('chunks/' + name + (minified ? '.min.js' : '.js'), (own as HTMLScriptElement).src).href;
}

function _djustIsCoreBundle() {
    return window.djust._clientBundle === 'core';
}

function _djustLoadScript(url: string, name: string, kind: string) {
    return new Promise<void>(function (resolve, reject) {
        const timeoutMs = window.djust._chunkLoadTimeoutMs || _DJUST_CHUNK_TIMEOUT_MS;
        const script = document.createElement('script');
        const timer = setTimeout(function () {
            script.remove();
            reject(new Error('[djust] ' + kind + ' ' + name + ' did not load within ' +
                timeoutMs + ' ms (' + url + ')'));
        }, timeoutMs);
        script.src = url;
        const nonce = _djustClientNonce();
        if (nonce) script.setAttribute('nonce', nonce);
        script.setAttribute(kind === 'client chunk' ? 'data-djust-chunk' : 'data-djust-widget-asset', name);
        script.onload = function () { clearTimeout(timer); resolve(); };
        script.onerror = function () {
            clearTimeout(timer);
            script.remove();
            reject(new Error('[djust] failed to load ' + kind + ' ' + name + ' from ' + url));
        };
        document.head.appendChild(script);
    });
}

// Resolve only configured static assets, from the trusted executing client
// tag. The widget markup supplies a registry key, never a script URL.
export function _djustLoadWidgetAsset(name: string) {
    const own = _djustClientScript;
    const raw = own?.getAttribute('data-djust-widget-assets');
    let url = null;
    if (raw) {
        try {
            const assets = JSON.parse(raw);
            const asset = assets && Object.hasOwn(assets, name) ? Reflect.get(assets, name) : null;
            if (typeof asset === 'string') url = _djustSameOriginScriptUrl(asset, own);
        } catch (_err) {
            if (globalThis.djustDebug) console.log('[djust] unreadable widget asset map');
        }
    }
    if (!url) return Promise.reject(new Error('[djust] missing or invalid widget asset'));
    return _djustLoadScript(url, name, 'widget asset');
}

/**
 * Load one client chunk. Resolves once its code has run; resolves at once
 * when it is already loaded or when the full bundle is running.
 * Public as `djust.loadClientChunk(name)`.
 */
export function loadClientChunk(name: string) {
    if (!_djustIsChunkName(name)) {
        return Promise.reject(new Error('[djust] unknown client chunk: ' + name));
    }
    // eslint-disable-next-line security/detect-object-injection
    if (!_djustIsCoreBundle() || _djustChunkLoaded[name]) return Promise.resolve();
    // eslint-disable-next-line security/detect-object-injection
    if (_djustChunkPromises[name]) return _djustChunkPromises[name];
    const url = _djustChunkUrl(name);
    if (!url) {
        return Promise.reject(new Error('[djust] cannot locate client chunk ' + name +
            ': the client script has no src (use the full bundle, client.min.js)'));
    }
    const promise = _djustLoadScript(url, name, 'client chunk');
    // eslint-disable-next-line security/detect-object-injection
    _djustChunkPromises[name] = promise;
    promise.catch(function () {
        // An explicit loadClientChunk() later may try again; page scans do not.
        // eslint-disable-next-line security/detect-object-injection
        if (_djustChunkPromises[name] === promise) delete _djustChunkPromises[name];
    });
    return promise;
}

/** Names of the chunks `root` needs that are not loaded yet (core bundle only). */
export function _djustNeededChunks(root: Root, changes?: ChangeSet) {
    if (!_djustIsCoreBundle()) return [];
    const scope = root || document;
    const needed = [];
    const pending = Object.keys(_DJUST_CHUNK_SELECTORS).filter(function (name) {
        // eslint-disable-next-line security/detect-object-injection
        return !_djustChunkLoaded[name] && !_djustChunkFailed[name];
    });
    // #4001: after a patch, only what it inserted or re-attributed.
    const matches = function (selector: string) {
        return changes ? _changedMatches(changes, selector).length > 0
            : !!(((scope as HTMLElement).matches && (scope as HTMLElement).matches(selector)) ||
                (scope.querySelector && scope.querySelector(selector)));
    };
    // One pass over the scanned elements for every pending selector; only a
    // hit is narrowed down to the chunks it names.
    if (pending.length && matches(pending.map(function (name) {
        // eslint-disable-next-line security/detect-object-injection
        return _DJUST_CHUNK_SELECTORS[name];
    }).join(','))) {
        for (const name of pending) {
            // eslint-disable-next-line security/detect-object-injection
            if (matches(_DJUST_CHUNK_SELECTORS[name])) needed.push(name);
        }
    }
    if (pending.indexOf('model-binding') !== -1 && needed.indexOf('model-binding') === -1 &&
        _djustHasNumberedModel(scope, changes)) needed.push('model-binding');
    for (const name of Object.keys(_DJUST_CHUNK_PAGE_TRIGGERS)) {
        // eslint-disable-next-line security/detect-object-injection
        if (_djustChunkLoaded[name] || _djustChunkFailed[name] || needed.indexOf(name) !== -1) continue;
        // eslint-disable-next-line security/detect-object-injection
        if (_DJUST_CHUNK_PAGE_TRIGGERS[name]()) needed.push(name);
    }
    return needed;
}

/**
 * Run `fn` once the chunks `root` needs have loaded: synchronously when none
 * are needed (every page without them, and the full bundle), otherwise after
 * they load. A chunk that fails to load is reported and `fn` still runs, so
 * the rest of the page works.
 */
export function _djustWithChunks(root: Root, fn: (...args: any[]) => any) {
    const needed = _djustNeededChunks(root);
    if (needed.length === 0) {
        fn();
        return;
    }
    if (globalThis.djustDebug) console.log('[djust] loading client chunks:', needed.join(', '));
    Promise.all(needed.map(function (name) {
        return loadClientChunk(name).catch(function (err: any) {
            _djustReportChunkFailure(name, err);
        });
    })).then(function () {
        // queueMicrotask, not inside .then: an exception from init surfaces
        // as an uncaught error rather than an unhandled rejection (#2185).
        queueMicrotask(fn);
    });
}

// ---------------------------------------------------------------------------
// Lazy stubs for the APIs core and applications call on chunked modules.
// The chunk replaces each stub with the real object when it runs; then
// _chunkReady() replays what the stub recorded.
// ---------------------------------------------------------------------------

let _djustUploadConfigs: any;
let _djustUploadsBindWanted = false;
let _djustSwMountData: any = null;

function _djustForwardAfterLoad(chunk: string, getTarget: () => any, method: string): (...args: any[]) => Promise<any> {
    return function () {
        const args = arguments;
        return loadClientChunk(chunk).then(function () {
            const target = getTarget();
            // `method` is a fixed API name from this module, never page input.
            // eslint-disable-next-line security/detect-object-injection
            const fn = target && !target._djustStub ? target[method] : null;
            if (typeof fn !== 'function') {
                throw new Error('[djust] client chunk ' + chunk + ' did not provide ' + method);
            }
            return fn.apply(target, args);
        });
    };
}

function _djustBackgroundLoad(chunk: string) {
    loadClientChunk(chunk).catch(function (err: any) {
        _djustReportChunkFailure(chunk, err);
        // The other hooks were waiting for this chunk's definitions.
        if (_DJUST_HOOK_DEFINITIONS.indexOf(chunk) !== -1) _djustMountNewHooks();
        _djustFlushHeldPushEvents(chunk);
    });
}

/**
 * After a patch: load, in the background, the chunks the patched subtree
 * now needs (a first dj-virtual list, CursorOverlay hook or tutorial bubble
 * rendered by a patch or live_redirect). Each chunk's ready handler then runs
 * its init over the document. Called from reinitAfterDOMUpdate().
 */
export function _djustLoadChunksFor(scope: Root, changes: ChangeSet) {
    for (const name of _djustNeededChunks(scope, changes)) _djustBackgroundLoad(name);
}

// Push events whose handler lives in a lazy chunk (uploads, djust:exec,
// djust:draft-clear, djust:trigger-submit) are held while that chunk loads
// and dispatched once it has run so its listener sees them.
const _djustHeldPushEvents: Params = {
    'uploads': [],
    'js-commands': [],
    'drafts': [],
    'form-polish': [],
    'hooks': [],
};

function _djustDispatchPushEventNow(event: string, payload: Params) {
    window.dispatchEvent(new CustomEvent('djust:push_event', {
        detail: { event: event, payload: payload }
    }));
    window.djust.dispatchPushEventToHooks(event, payload);
}

function _djustHeldChunkForPushEvent(event: string) {
    if (typeof event !== 'string') return null;
    if (event.indexOf('upload') !== -1 &&
        window.djust.uploads && window.djust.uploads._djustStub &&
        _djustChunkPromises['uploads']) {
        return 'uploads';
    }
    if (!_djustIsCoreBundle()) return null;
    if (event === 'djust:exec' && window.djust.js && window.djust.js._djustStub && !_djustChunkFailed['js-commands']) {
        return 'js-commands';
    }
    if (event === 'djust:draft-clear' && !window.djust._drafts && !_djustChunkFailed['drafts']) {
        return 'drafts';
    }
    if (event === 'djust:trigger-submit' && !window.djust.formPolish && !_djustChunkFailed['form-polish']) {
        return 'form-polish';
    }
    // A hook the same answer put in the page has yet to be mounted.
    // eslint-disable-next-line dot-notation
    if (_djustChunkPromises['hooks'] && !_djustChunkLoaded['hooks']) return 'hooks';
    return null;
}

export function _djustDispatchPushEvent(event: string, payload: Params) {
    const chunk = _djustHeldChunkForPushEvent(event);
    if (chunk) {
        // eslint-disable-next-line security/detect-object-injection
        _djustHeldPushEvents[chunk].push([event, payload]);
        if (chunk !== 'uploads') _djustBackgroundLoad(chunk);
        return;
    }
    _djustDispatchPushEventNow(event, payload);
}

function _djustFlushHeldPushEvents(chunk: string) {
    if (!Object.prototype.hasOwnProperty.call(_djustHeldPushEvents, chunk)) return;
    // eslint-disable-next-line security/detect-object-injection
    const held = _djustHeldPushEvents[chunk].splice(0);
    // Through the check again: a hook can still be waiting for its chunk.
    for (const entry of held) _djustDispatchPushEvent(entry[0], entry[1]);
}

if (!window.djust.uploads) {
    const getUploads = function () { return window.djust.uploads; };
    window.djust.uploads = {
        _djustStub: true,
        // A mount that declares uploads needs the chunk even when its inputs
        // arrive later; the configs are replayed when it runs.
        setConfigs: function (configs: Params) {
            _djustUploadConfigs = configs;
            if (configs && Object.keys(configs).length > 0) _djustBackgroundLoad('uploads');
        },
        bindHandlers: function () {
            _djustUploadsBindWanted = true;
            if (document.querySelector(_DJUST_CHUNK_SELECTORS.uploads)) _djustBackgroundLoad('uploads');
        },
        handleProgress: _djustForwardAfterLoad('uploads', getUploads, 'handleProgress'),
        handleResumed: _djustForwardAfterLoad('uploads', getUploads, 'handleResumed'),
        queueClipboardFiles: _djustForwardAfterLoad('uploads', getUploads, 'queueClipboardFiles'),
        cancelUpload: _djustForwardAfterLoad('uploads', getUploads, 'cancelUpload'),
        uploadFile: _djustForwardAfterLoad('uploads', getUploads, 'uploadFile'),
        uploadPresigned: _djustForwardAfterLoad('uploads', getUploads, 'uploadPresigned'),
    };
}

if (!window.djust.registerServiceWorker) {
    const getDjust = function () { return window.djust; };
    window.djust.registerServiceWorker = _djustForwardAfterLoad('service-worker', getDjust, 'registerServiceWorker');
}

if (!window.djust._sw) {
    // Core calls only applyMountMetadata unguarded; the rest it type-checks.
    window.djust._sw = {
        _djustStub: true,
        applyMountMetadata: function (data: ServerFrame) {
            if (data && data.type === 'mount') _djustSwMountData = data;
        },
    };
}

// djust.resetViewport / teardownInfiniteScroll act on the containers the
// infinite-scroll chunk tracks; before it has loaded there are none, so they
// do nothing. djust.initInfiniteScroll stays undefined until then: core skips
// the dj-viewport-* pass without it.
if (!window.djust.resetViewport) window.djust.resetViewport = function () {};
if (!window.djust.teardownInfiniteScroll) window.djust.teardownInfiniteScroll = function () {};

// #4519: lazy stubs for the remaining chunked modules.
function _djustParseCommandValue(value: any) {
    if (typeof value !== 'string') return null;
    const t = value.trim();
    if (!t.startsWith('[[')) return null;
    try {
        const p = JSON.parse(t);
        return Array.isArray(p) && p.length > 0 && Array.isArray(p[0]) ? p : null;
    } catch (_e) { return null; }
}

const _djustPendingCommands: any[] = [];
if (!window.djust.js) {
    const mkChain = function (ops: any[]) {
        const add = function (op: any, args: Params): any { return mkChain(ops.concat([[op, args || {}]])); };
        const target = function (op: any, sel: string, opt: Params) {
            const a = Object.assign({}, opt || {});
            if (sel) a.to = sel;
            return add(op, a);
        };
        return {
            ops: ops,
            show: function (s: any, o: any) { return target('show', s, o); },
            hide: function (s: any, o: any) { return target('hide', s, o); },
            toggle: function (s: any, o: any) { return target('toggle', s, o); },
            addClass: function (n: any, o: any) { return add('add_class', Object.assign({ names: n }, o || {})); },
            removeClass: function (n: any, o: any) { return add('remove_class', Object.assign({ names: n }, o || {})); },
            transition: function (n: any, o: any) { return add('transition', Object.assign({ names: n, time: 200 }, o || {})); },
            setAttr: function (n: any, v: any, o: any) { return add('set_attr', Object.assign({ attr: [n, v] }, o || {})); },
            removeAttr: function (n: any, o: any) { return add('remove_attr', Object.assign({ attr: n }, o || {})); },
            focus: function (s: any, o: any) { return target('focus', s, o); },
            dispatch: function (ev: string, o: any) { return add('dispatch', Object.assign({ event: ev, bubbles: true }, o || {})); },
            push: function (ev: string, o: any) { return add('push', Object.assign({ event: ev }, o || {})); },
            ext: function (n: any, o: any) { return add('ext.' + n, Object.assign({}, o || {})); },
            setLocal: function (k: any, v: any, o: any) { return add('set_local', Object.assign({ key: k, value: v }, o || {})); },
            optimisticAppend: function (s: any, o: any) { return target('optimistic_append', s, o); },
            optimisticPrepend: function (s: any, o: any) { return target('optimistic_prepend', s, o); },
            optimisticRemove: function (s: any, o: any) { return target('optimistic_remove', s, o); },
            toggleLocal: function (k: any, o: any) { return add('toggle_local', Object.assign({ key: k }, o || {})); },
            exec: function (el: HTMLElement) {
                return loadClientChunk('js-commands').then(function () {
                    return window.djust.js._executeOps(ops, el || document.body);
                });
            },
            toString: function () { return JSON.stringify(ops); },
        };
    };
    const runOps = _djustForwardAfterLoad('js-commands', function () { return window.djust.js; }, '_executeOps');
    const empty = mkChain([]);
    window.djust.js = Object.assign({
        _djustStub: true,
        chain: function () { return mkChain([]); },
        _parseCommandValue: _djustParseCommandValue,
        _executeOps: runOps,
        _tryExecuteAttribute: function (val: any, el: HTMLElement, ctx?: Params) {
            const ops = _djustParseCommandValue(val);
            return ops ? runOps(ops, el, ctx).then(function () { return true; }) : Promise.resolve(false);
        },
    }, empty);
    delete window.djust.js.ops;
    delete window.djust.js.exec;
    delete window.djust.js.toString;
}

if (!window.djust.commands) {
    window.djust.commands = {
        _djustStub: true,
        register: function (name: string, fn: (...args: any[]) => any) {
            _djustPendingCommands.push([name, fn]);
            _djustBackgroundLoad('js-commands');
        },
    };
}

const _djustPendingWidgets: any[] = [];
if (!window.djust.widgets) {
    window.djust.widgets = {
        _djustStub: true,
        register: function (name: string, adapter: any) {
            _djustPendingWidgets.push([name, adapter]);
            _djustBackgroundLoad('widgets');
        },
    };
}

const _djustHeldStreamFrames: any[] = [];
if (!window.djust.handleStreamMessage) {
    const streamStub = function (data: ServerFrame) {
        _djustHeldStreamFrames.push(data);
        _djustBackgroundLoad('streaming');
    };
    streamStub._djustStub = true;
    window.djust.handleStreamMessage = streamStub;
}

if (!window.djust.childView) {
    window.djust.childView = {
        _djustStub: true,
        handleChildUpdate: _djustForwardAfterLoad('child-view', function () { return window.djust.childView; }, 'handleChildUpdate'),
    };
}

if (!window.djust.stickyPreserve) {
    window.djust.stickyPreserve = {
        _djustStub: true,
        handleStickyUpdate: _djustForwardAfterLoad('child-view', function () { return window.djust.stickyPreserve; }, 'handleStickyUpdate'),
        stashStickySubtrees: function () {},
        reconcileStickyHold: function () {},
        reattachStickyAfterMount: function () {},
        clearStash: function () {},
    };
}

if (!window.djust.activityVisible) window.djust.activityVisible = function () { return true; };

if (!window.djust.lazyFill) {
    const lazyFillStub = function () { _djustBackgroundLoad('lazy-fill'); };
    lazyFillStub._djustStub = true;
    window.djust.lazyFill = lazyFillStub;
}

if (!window.djust.flash) {
    const getFlash = function () { return window.djust.flash; };
    const fwdHandle = _djustForwardAfterLoad('flash', getFlash, 'handleFlash');
    const fwdShow = _djustForwardAfterLoad('flash', getFlash, 'show');
    window.djust.flash = {
        _djustStub: true,
        handleFlash: function (data: ServerFrame) {
            if (!document.getElementById('dj-flash-container')) return;
            return fwdHandle(data);
        },
        show: function (level: string, msg: string) {
            if (!document.getElementById('dj-flash-container')) return;
            return fwdShow(level, msg);
        },
        clear: function () {},
        dismiss: function () {},
    };
}

// ---- hooks, dj-model and navigation (#4526) ----

// The chunks that define hooks of their own.
const _DJUST_HOOK_DEFINITIONS = ['cursor-overlay', 'widgets', 'colocated-hooks'];
let _djustHooksOffline = false;

/** Mount the hooks a chunk makes possible, once every definition asked for is there. */
function _djustMountNewHooks() {
    // Before init and during a TurboNav swap the page's own pass mounts them.
    if (!window.djustInitialized || _djustTurboSwapping) return;
    for (const name of _DJUST_HOOK_DEFINITIONS) {
        // eslint-disable-next-line security/detect-object-injection
        if (_djustChunkPromises[name] && !_djustChunkLoaded[name]) return;
    }
    window.djust.mountHooks(document);
}

// For an app that adds markup of its own and then asks djust to set it up.
function _djustLoadForMarkup(root?: Root) {
    for (const name of _djustNeededChunks(root || document)) _djustBackgroundLoad(name);
}

if (!window.djust.mountHooks) {
    const none = function () {};
    Object.assign(window.djust, {
        mountHooks: _djustLoadForMarkup,
        getHook: function () { return null; },
        beforeUpdateHooks: none,
        updateHooks: none,
        destroyAllHooks: none,
        dispatchPushEventToHooks: none,
        // A hook mounted while the connection is down is told so.
        notifyHooksDisconnected: function () { _djustHooksOffline = true; },
        notifyHooksReconnected: function () { _djustHooksOffline = false; },
    });
}

if (!window.djust.bindModelElements) window.djust.bindModelElements = _djustLoadForMarkup;

// The page's URL when the client script ran. 18-navigation.ts compares the
// address bar with it after a back or forward.
const _djustFirstUrl = window.djust._firstUrl = { pathname: window.location.pathname, search: window.location.search };

if (!window.djust.navigation) {
    const none = function () {};
    window.djust.navigation = {
        _djustStub: true,
        handleNavigation: function (data: ServerFrame) {
            loadClientChunk('navigation').then(function () {
                window.djust.navigation.handleNavigation(data);
            }, function (err: any) {
                _djustReportChunkFailure('navigation', err);
                if (data.action !== 'live_redirect') return;
                // Without the chunk the browser can still go there.
                const url = new URL(data.path, window.location.origin);
                for (const [key, value] of Object.entries(data.params || {})) {
                    for (const item of ([] as any[]).concat(value)) {
                        if (item !== null && item !== undefined && item !== '') url.searchParams.append(key, String(item));
                    }
                }
                const safe = window.djust.safeNavigationTarget(url.toString());
                if (safe) window.location.href = safe; // codeql[js/xss] -- validated via safeNavigationTarget
            });
        },
        scrollToPendingHash: none,
        bindDirectives: none,
        updateAriaCurrent: none,
    };
}

// The back and forward buttons: here for every bundle, handled in
// 18-navigation.ts.
window.addEventListener('popstate', function (event) {
    if (window.djust.navigation._handlePopstate) {
        window.djust.navigation._handlePopstate(event);
        return;
    }
    loadClientChunk('navigation').then(function () {
        window.djust.navigation._handlePopstate?.(event);
    }, function (err: any) {
        _djustReportChunkFailure('navigation', err);
        // The address bar names another page than the one shown.
        if (window.location.pathname + window.location.search !==
            _djustFirstUrl.pathname + _djustFirstUrl.search) window.location.reload();
    });
});

if (!window.djust.call) {
    window.djust.call = _djustForwardAfterLoad('server-functions', function () { return window.djust; }, 'call');
}

if (!window.djust.djLayout) {
    window.djust.djLayout = {
        _djustStub: true,
        applyLayout: _djustForwardAfterLoad('dj-layout', function () { return window.djust.djLayout; }, 'applyLayout'),
    };
}

// htmx can swap a lazy or previously hydrated view onto a page that had none.
document.addEventListener('htmx:load', function (event) {
    if (!window.djustInitialized || !_djustIsCoreBundle() || window.djust.lazyHydration) return;
    const elt = event && (event as CustomEvent).detail && (event as CustomEvent).detail.elt;
    if (!elt || typeof elt.querySelector !== 'function') return;
    const sel = '[dj-view][dj-lazy],[dj-view][data-live-hydrated]';
    if ((elt.matches && elt.matches(sel)) || elt.querySelector(sel)) {
        loadClientChunk('lazy-hydration').then(function () {
            window.djust.lazyHydration?.adopt(elt);
        }).catch(function (err: any) { _djustReportChunkFailure('lazy-hydration', err); });
    }
});

// The last element focused outside any dialog, tracked from the start (#4320).
// keyboard-nav returns focus there when a modal closes; when that chunk loads
// after a patch rendered the first modal, showModal() has already moved focus
// into the dialog, so the opener is known only from here. 51-keyboard-nav.ts
// seeds its own tracker with it.
export let _djustOutsideFocus: Element | null = null;
document.addEventListener('focusin', function (e) {
    const el = e.target;
    if (el && (el as HTMLElement).closest && !(el as HTMLElement).closest('[role="dialog"], .dj-modal')) _djustOutsideFocus = el as HTMLElement;
}, true);

// Called by each chunk after its code has run (see build-client.sh).
const _DJUST_CHUNK_READY: Params = {
    'uploads': function () {
        const uploads = window.djust.uploads;
        if (_djustUploadConfigs !== undefined) uploads.setConfigs(_djustUploadConfigs);
        if (_djustUploadsBindWanted || window.djustInitialized) uploads.bindHandlers(document);
        _djustFlushHeldPushEvents('uploads');
    },
    'virtual-list': function () {
        if (window.djustInitialized) window.djust.initVirtualLists(document);
    },
    'cursor-overlay': _djustMountNewHooks,
    'tutorial': function () {},
    'service-worker': function () {
        if (_djustSwMountData) window.djust._sw.applyMountMetadata(_djustSwMountData);
        _djustSwMountData = null;
        // The hover prefetch layer posts to the worker this page now uses.
        if (_djustSwControlled()) _djustBackgroundLoad('prefetch');
    },
    // These modules set themselves up when they run (each installs its
    // document listeners or observer and scans the page at once when the
    // document is already parsed), so their handlers have nothing to do.
    'component-behaviors': function () {},
    'keyboard-nav': function () {},
    'error-overlay': function () {},
    'dj-style': function () {},
    'flip': function () {},
    'transitions': function () {},
    'prefetch': function () {},
    'track-static': function () {},
    'dialog': function () {},
    'infinite-scroll': function () {
        if (window.djustInitialized) window.djust.initInfiniteScroll(document);
    },
    // #4519
    'js-commands': function () {
        for (const entry of _djustPendingCommands.splice(0)) {
            window.djust.commands.register(entry[0], entry[1]);
        }
        _djustFlushHeldPushEvents('js-commands');
    },
    'local-bindings': function () {
        if (window.djustInitialized && window.djust._localBindings) {
            window.djust._localBindings.sync(document);
        }
    },
    'lazy-hydration': function () {
        if (window.djustInitialized && !_djustTurboSwapping && window.djust.lazyHydration) {
            window.djust.lazyHydration.init();
            window.djust.lazyHydration.registerNew(document, null);
        }
    },
    'drafts': function () {
        if (window.djustInitialized && !_djustTurboSwapping && window.djust._drafts) {
            window.djust._drafts.applyClearFlag(null);
            window.djust._drafts.sync(false, null);
        }
        _djustFlushHeldPushEvents('drafts');
    },
    'widgets': function () {
        for (const entry of _djustPendingWidgets.splice(0)) {
            window.djust.widgets.register(entry[0], entry[1]);
        }
        _djustMountNewHooks();
    },
    'streaming': function () {
        for (const frame of _djustHeldStreamFrames.splice(0)) {
            window.djust.handleStreamMessage(frame);
        }
    },
    'child-view': function () {},
    'dj-mutation': function () {},
    'form-polish': function () {
        _djustFlushHeldPushEvents('form-polish');
    },
    'activity': function () {},
    'lazy-fill': function () {},
    'colocated-hooks': function () {
        if (window.djustInitialized) {
            window.djust.extractColocatedHooks(document);
            _djustMountNewHooks();
        }
    },
    'audio': function () {},
    'sticky-scroll': function () {},
    'flash': function () {},
    'server-functions': function () {},
    'dj-layout': function () {},
    'offline-queue': function () {},
    // #4526
    'hooks': function () {
        if (_djustHooksOffline) window.djust.notifyHooksDisconnected();
        _djustMountNewHooks();
        _djustFlushHeldPushEvents('hooks');
    },
    'model-binding': function () {
        if (window.djustInitialized) window.djust.bindModelElements(document);
    },
    'loading-states': function () {
        if (window.djustInitialized) globalLoadingManager.scanAndRegister();
    },
    'navigation': function () {
        if (window.djustInitialized) window.djust.navigation.bindDirectives(document);
    },
};

window.djust._chunkShouldRun = function (name: string) {
    // eslint-disable-next-line security/detect-object-injection
    return _djustIsCoreBundle() && !_djustChunkLoaded[name];
};

window.djust._chunkReady = function (name: string) {
    if (!Object.prototype.hasOwnProperty.call(_DJUST_CHUNK_READY, name)) return;
    // eslint-disable-next-line security/detect-object-injection
    _djustChunkLoaded[name] = true;
    try {
        // eslint-disable-next-line security/detect-object-injection
        _DJUST_CHUNK_READY[name]();
    } catch (err) {
        console.error('[djust] client chunk ' + name + ' failed to start:', err);
    }
};

// PRIVATE: window.djust._chunkScope is not an API. It holds what the chunks
// import from the core. The build turns each of those names into a read through
// this object, so a binding that changes needs a getter (liveViewWS). A test
// compares this list with the chunks' imports (client-chunks-4007). Only the core bundle exposes it: the build calls
// this from the core bundle's last line.
//
// It is reached through window.djust: the build adds that line, so tsc and
// ESLint would report the function as unused.
export function _djustExposeChunkScope() {
    window.djust._chunkScope = Object.freeze({
        get liveViewWS() { return liveViewWS; },
        setLiveViewWS: setLiveViewWS,
        isWSConnected: isWSConnected,
        slotIdFor: slotIdFor,
        slotFrameFields: slotFrameFields,
        // Reassigned around the send that leaves the page, so read live.
        get teardownEventTransport() { return teardownEventTransport; },
        _changedMatches: _changedMatches,
        globalLoadingManager: globalLoadingManager,
        markSlotOf: markSlotOf,
        replaceContainerHtml: replaceContainerHtml,
        get _djustOutsideFocus() { return _djustOutsideFocus; },
        LiveViewWebSocket: LiveViewWebSocket,
        UNSAFE_KEYS: UNSAFE_KEYS,
        _readControls: _readControls,
        _scanSet: _scanSet,
        _startHttpOnlyTransport: _startHttpOnlyTransport,
        _warnDeadScripts: _warnDeadScripts,
        _writeControl: _writeControl,
        djustQueryParams: djustQueryParams,
        findPageViewContainer: findPageViewContainer,
        handleEvent: handleEvent,
        installSlotListeners: installSlotListeners,
        registerSlot: registerSlot,
        reinitAfterDOMUpdate: reinitAfterDOMUpdate,
        teardownPollsIn: teardownPollsIn,
    });
}

window.djust._exposeChunkScope = _djustExposeChunkScope;
window.djust.loadClientChunk = loadClientChunk;
window.djust._neededClientChunks = _djustNeededChunks;
window.djust._loadWidgetAsset = _djustLoadWidgetAsset;
