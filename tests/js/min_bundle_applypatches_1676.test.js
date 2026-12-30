/**
 * #1676 / #4526 — guard the minified bundles against cross-module mangling
 * ReferenceErrors (`Uncaught ReferenceError: ie is not defined` in
 * client.min.js, production-only).
 *
 * Historically (#1676), terser `--keep-fnames` worked around cross-module
 * mangling breaks caused by bare cross-IIFE references. With the TypeScript +
 * esbuild pipeline (#4526) and the #1706/#1716 cross-IIFE static guard, global
 * `--keep-fnames` is no longer needed (saving ~4 KB gzipped on core and ~5 KB
 * gzipped on full). Instead, this test enforces TWO stronger invariants across
 * BOTH `client.min.js` and `client-core.min.js`:
 *
 *   1. Structural: ESLint `no-undef` finds ZERO unbound/free identifiers in
 *      the minified output (catches ANY mangled or relocated symbol reference,
 *      not just `applyPatches`).
 *   2. Behavioral: executing the real minified bundles in JSDOM exposes a
 *      working `window.djust.applyPatches` function (and `_applyPatches` alias)
 *      without throwing ReferenceError.
 */

import { describe, it, expect } from 'vitest';
import { JSDOM } from 'jsdom';
import { Linter } from 'eslint';
import fs from 'fs';

const FULL_MIN = fs.readFileSync('./python/djust/static/djust/client.min.js', 'utf-8');
const CORE_MIN = fs.readFileSync('./python/djust/static/djust/client-core.min.js', 'utf-8');

function getBrowserGlobals() {
    const { window } = new JSDOM('', { url: 'http://localhost/' });
    const globals = {};
    for (let o = window; o; o = Object.getPrototypeOf(o)) {
        for (const k of Object.getOwnPropertyNames(o)) globals[k] = 'readonly';
    }
    for (const k of Object.getOwnPropertyNames(globalThis)) globals[k] = 'readonly';
    for (const k of [
        'indexedDB',
        'IDBKeyRange',
        'caches',
        'DataTransfer',
        'matchMedia',
        'EventSource',
        'requestIdleCallback',
    ]) {
        globals[k] = 'readonly';
    }
    return globals;
}

describe('minified bundles: zero unbound identifiers and applyPatches intact (#1676, #4526)', () => {
    const browserGlobals = getBrowserGlobals();

    for (const [label, code] of [
        ['client.min.js', FULL_MIN],
        ['client-core.min.js', CORE_MIN],
    ]) {
        it(`${label} has zero unbound/free identifiers (no-undef)`, () => {
            const messages = new Linter().verify(code, {
                languageOptions: { ecmaVersion: 2022, sourceType: 'script', globals: browserGlobals },
                rules: { 'no-undef': 'error' },
            });
            const undefs = messages
                .filter((m) => m.ruleId === 'no-undef' || m.fatal)
                .map((m) => `${m.line}:${m.column}: ${m.message}`);
            expect(undefs).toEqual([]);
        });

        it(`${label} executes in JSDOM and exposes working window.djust.applyPatches`, () => {
            const dom = new JSDOM('<!DOCTYPE html><html><body><div dj-root><span dj-id="1">old</span></div></body></html>', {
                url: 'http://localhost/',
                runScripts: 'dangerously',
            });
            dom.window.DJUST_USE_WEBSOCKET = false;
            dom.window.eval(code);
            expect(typeof dom.window.djust.applyPatches).toBe('function');
            expect(typeof dom.window.djust._applyPatches).toBe('function');
            expect(dom.window.djust._applyPatches).toBe(dom.window.djust.applyPatches);
        });
    }
});
