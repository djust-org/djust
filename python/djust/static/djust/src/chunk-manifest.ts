/**
 * Single typed TypeScript source of truth for on-demand client chunks (#4007, #4320, #4526).
 *
 * Consumed directly by `scripts/build-client.mjs` and verified against:
 *   - `python/djust/_client_chunks.py` (`CLIENT_CHUNKS`)
 *   - `python/djust/static/djust/src/13c-chunk-loader.js` (`_DJUST_CHUNK_READY`)
 *   - `DjustChunkScope` in `src/types.ts` (compile-time check via `tsc --noEmit`)
 */

import type { DjustChunkName, DjustChunkSpec } from './types.ts';

export const CHUNK_SPECS: readonly DjustChunkSpec[] = [
    {
        name: 'uploads',
        modules: ['15-uploads.js'],
        bridgedScope: ['liveViewWS', 'isWSConnected', 'slotIdFor', 'slotFrameFields'],
    },
    {
        name: 'virtual-list',
        modules: ['29-virtual-list.js'],
        bridgedScope: [],
    },
    {
        name: 'cursor-overlay',
        modules: ['16-cursor-overlay.js'],
        bridgedScope: [],
    },
    {
        name: 'tutorial',
        modules: ['28-tutorial-bubble.js'],
        bridgedScope: [],
    },
    {
        name: 'service-worker',
        modules: ['33-sw-registration.js', '46-state-snapshot.js'],
        bridgedScope: ['findPageViewContainer'],
    },
    // #4320, slice 2: remaining dj-* and DEBUG-triggered feature modules.
    {
        name: 'component-behaviors',
        modules: ['53-component-behaviors.js'],
        bridgedScope: [],
    },
    {
        name: 'keyboard-nav',
        modules: ['51-keyboard-nav.js'],
        bridgedScope: ['_djustOutsideFocus'],
    },
    {
        name: 'error-overlay',
        modules: ['36-error-overlay.js', '47-hvr.ts'],
        bridgedScope: [],
    },
    {
        name: 'dj-style',
        modules: ['54-dj-style.js'],
        bridgedScope: [],
    },
    {
        name: 'flip',
        modules: ['44-dj-flip.js'],
        bridgedScope: [],
    },
    {
        name: 'transitions',
        modules: [
            '40a-transition-helpers.js',
            '41-dj-transition.js',
            '42-dj-remove.js',
            '43-dj-transition-group.js',
        ],
        bridgedScope: ['_destroyDetachedHooks'],
    },
    {
        name: 'infinite-scroll',
        modules: ['30-infinite-scroll.js'],
        bridgedScope: [],
    },
    {
        name: 'prefetch',
        modules: ['22-prefetch.js'],
        bridgedScope: [],
    },
    {
        name: 'track-static',
        modules: ['39-dj-track-static.js'],
        bridgedScope: [],
    },
    {
        name: 'dialog',
        modules: ['35-dj-dialog.ts'],
        bridgedScope: [],
    },
    // #4519: remaining optional feature modules trimmed from client-core.
    {
        name: 'js-commands',
        modules: ['26-js-commands.js', '27-exec-listener.js'],
        bridgedScope: ['djLog'],
    },
    {
        name: 'local-bindings',
        modules: ['55-local-bindings.js'],
        bridgedScope: [],
    },
    {
        name: 'lazy-hydration',
        modules: ['13-lazy-hydration.js'],
        bridgedScope: [
            'LiveViewWebSocket',
            '_scanSet',
            '_startHttpOnlyTransport',
            'djLog',
            'djustQueryParams',
            'findPageViewContainer',
            'handleEvent',
            'installSlotListeners',
            'isWSConnected',
            'liveViewWS',
            'registerSlot',
            'reinitAfterDOMUpdate',
        ],
    },
    {
        name: 'drafts',
        modules: ['06-draft-manager.js'],
        bridgedScope: ['UNSAFE_KEYS', '_readControls', '_scanSet', '_writeControl', 'djLog'],
    },
    {
        name: 'widgets',
        modules: ['55-widgets.js'],
        bridgedScope: [],
    },
    {
        name: 'streaming',
        modules: ['17-streaming.js'],
        bridgedScope: ['_warnDeadScripts', 'reinitAfterDOMUpdate', 'teardownPollsIn'],
    },
    {
        name: 'child-view',
        modules: ['45-child-view.js'],
        bridgedScope: [],
    },
    {
        name: 'dj-mutation',
        modules: ['37-dj-mutation.js'],
        bridgedScope: [],
    },
    {
        name: 'form-polish',
        modules: ['34-form-polish.js'],
        bridgedScope: ['djLog'],
    },
    {
        name: 'activity',
        modules: ['49-activity.js'],
        bridgedScope: [],
    },
    {
        name: 'lazy-fill',
        modules: ['50-lazy-fill.ts'],
        bridgedScope: [],
    },
    {
        name: 'colocated-hooks',
        modules: ['32-colocated-hooks.js'],
        bridgedScope: [],
    },
    {
        name: 'audio',
        modules: ['51-audio-loader.js'],
        bridgedScope: [],
    },
    {
        name: 'sticky-scroll',
        modules: ['38-dj-sticky-scroll.ts'],
        bridgedScope: [],
    },
    {
        name: 'flash',
        modules: ['23-flash.ts'],
        bridgedScope: [],
    },
    {
        name: 'server-functions',
        modules: ['48-server-functions.ts'],
        bridgedScope: [],
    },
    {
        name: 'dj-layout',
        modules: ['40-dj-layout.ts'],
        bridgedScope: [],
    },
] as const;

export const CHUNK_NAMES: readonly DjustChunkName[] = CHUNK_SPECS.map((s) => s.name);

export const CHUNK_MODULE_SET: ReadonlySet<string> = new Set(
    CHUNK_SPECS.flatMap((s) => s.modules),
);

export function isChunkModule(filename: string): boolean {
    return CHUNK_MODULE_SET.has(filename);
}

export function findChunkForModule(filename: string): DjustChunkSpec | undefined {
    return CHUNK_SPECS.find((s) => s.modules.includes(filename));
}
