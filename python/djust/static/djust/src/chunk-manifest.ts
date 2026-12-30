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
        modules: ['33-sw-registration.js'],
        bridgedScope: [],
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
        bridgedScope: [],
    },
    {
        name: 'error-overlay',
        modules: ['36-error-overlay.js'],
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
