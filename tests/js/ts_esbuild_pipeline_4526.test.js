/**
 * GA-12 (#4526): TypeScript + esbuild browser client pipeline tests.
 *
 * Covers:
 *   1. Typed chunk manifest (`src/chunk-manifest.ts`) parity & integrity.
 *   2. `discoverModules()` deterministic ordering and duplicate `.js`/`.ts` refusal.
 *   3. `compileSourceModule()` esbuild TypeScript compilation & source maps.
 *   4. `rewriteChunkScopeRefs()` scope-aware Acorn AST rewriting (free refs,
 *      shorthand properties, strings/comments/properties/object keys/shadowed locals).
 *   5. Built production artifacts (`client.min.js`, `client-core.min.js`, `chunks/*.min.js`):
 *      no `sourceMappingURL` leak (#2662), valid `client-sizes.json` metadata.
 */

import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
    compileSourceModule,
    discoverModules,
    loadChunkSpecs,
    rewriteChunkScopeRefs,
} from '../../scripts/build-client.mjs';

const STATIC_DIR = path.resolve('python/djust/static/djust');
const SRC_DIR = path.join(STATIC_DIR, 'src');

describe('TypeScript + esbuild client build pipeline (#4526)', () => {
    it('loads typed CHUNK_SPECS from src/chunk-manifest.ts with valid module targets', () => {
        const specs = loadChunkSpecs(SRC_DIR);
        expect(specs.length).toBeGreaterThanOrEqual(15);
        const dialog = specs.find((s) => s.name === 'dialog');
        expect(dialog).toBeDefined();
        expect(dialog.modules).toEqual(['35-dj-dialog.ts']);
        for (const spec of specs) {
            for (const mod of spec.modules) {
                expect(fs.existsSync(path.join(SRC_DIR, mod)), `${spec.name}: ${mod}`).toBe(true);
            }
        }
    });

    it('discoverModules orders numbered .js and .ts modules and refuses duplicate stems', () => {
        const realMods = discoverModules(SRC_DIR);
        expect(realMods.length).toBe(65);
        expect(realMods.filter((m) => m.endsWith('.ts')).length).toBeGreaterThanOrEqual(13);

        const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'djust-ts-mods-'));
        try {
            fs.writeFileSync(path.join(tmp, '01-a.js'), '// js\n');
            fs.writeFileSync(path.join(tmp, '01-a.ts'), '// ts\n');
            expect(() => discoverModules(tmp)).toThrow(/Duplicate client module stem "01-a"/);
        } finally {
            fs.rmSync(tmp, { recursive: true, force: true });
        }
    });

    it('compileSourceModule transpiles TypeScript via esbuild and strips type annotations', () => {
        const res = compileSourceModule(path.join(SRC_DIR, '02b-safe-nav.ts'));
        expect(res.isTs).toBe(true);
        expect(res.map).toBeTruthy();
        expect(res.code).not.toContain('import type');
        expect(res.code).not.toContain(': string | null');
        expect(res.code).toContain('safeNavigationTarget');
    });

    it('rewriteChunkScopeRefs uses AST scope analysis (no regex corruption)', () => {
        const input = `
            function run(arg) {
                // Comment mentioning liveViewWS must stay untouched
                const msg = "liveViewWS is a string";
                const obj = { liveViewWS: 1, other: obj2.liveViewWS };
                const shorthand = { liveViewWS };
                if (isWSConnected()) {
                    liveViewWS.send(slotIdFor(arg));
                }
                function shadowed(liveViewWS) {
                    return liveViewWS;
                }
                {
                    const isWSConnected = () => false;
                    isWSConnected();
                }
                return { msg, obj, shorthand, shadowed };
            }
        `;
        const out = rewriteChunkScopeRefs(input, ['liveViewWS', 'isWSConnected', 'slotIdFor']);
        expect(out).toContain('// Comment mentioning liveViewWS must stay untouched');
        expect(out).toContain('"liveViewWS is a string"');
        expect(out).toContain('{ liveViewWS: 1, other: obj2.liveViewWS }');
        expect(out).toContain('{ liveViewWS: __djScope.liveViewWS }');
        expect(out).toContain('if (__djScope.isWSConnected())');
        expect(out).toContain('__djScope.liveViewWS.send(__djScope.slotIdFor(arg))');
        // Shadowed bindings are NOT rewritten
        expect(out).toContain('function shadowed(liveViewWS) {\n                    return liveViewWS;');
        expect(out).toContain('const isWSConnected = () => false;\n                    isWSConnected();');
    });

    it('records typescript+esbuild metadata in client-sizes.json and strips sourceMappingURL', () => {
        const manifest = JSON.parse(fs.readFileSync(path.join(STATIC_DIR, 'client-sizes.json'), 'utf8'));
        expect(manifest.pipeline).toBe('typescript+esbuild');
        expect(manifest.unminified.ts_modules).toBeGreaterThanOrEqual(13);
        expect(manifest.unminified.ts_modules + manifest.unminified.js_modules).toBe(
            manifest.unminified.modules
        );
        // Core and full minified bundles must shrink vs pre-#4526 baseline (74.8 KB / 100.2 KB)
        expect(manifest.core.kb).toBeLessThan(73.0);
        expect(manifest.shipped.kb).toBeLessThan(98.0);

        for (const rel of ['client.min.js', 'client-core.min.js', 'chunks/dialog.min.js']) {
            const text = fs.readFileSync(path.join(STATIC_DIR, rel), 'utf8');
            expect(text).not.toMatch(/sourceMappingURL/);
        }
    });
});
