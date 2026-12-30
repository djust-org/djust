#!/usr/bin/env node
/**
 * TypeScript + esbuild browser client build pipeline for djust (#4526).
 *
 * Replaces the hand-concatenated shell + perl regex + `terser --keep-fnames`
 * pipeline with:
 *   1. Typed chunk manifest loaded directly from `src/chunk-manifest.ts`
 *   2. esbuild TypeScript compilation for all `src/[0-9]*.ts` modules
 *   3. Acorn AST scope-aware chunk binding rewriter (`__djScope.<name>`)
 *   4. esbuild + Terser multi-pass production minification WITHOUT `--keep-fnames`
 *   5. Build-time free-identifier AST check on chunks and minified bundles
 *   6. Deterministic gzip (`mtime: 0`) + brotli siblings and `client-sizes.json`
 *
 * Output files (under `python/djust/static/djust/`):
 *   - `client.js` / `client.min.js` (+ gitignored `.map`, `.gz`, `.br`)
 *   - `client-core.js` / `client-core.min.js` (+ gitignored `.map`, `.gz`, `.br`)
 *   - `chunks/<name>.js` / `chunks/<name>.min.js` (+ gitignored `.map`, `.gz`, `.br`)
 *   - `debug-panel.js` (unminified, served only under DEBUG)
 *   - `client-sizes.json` (committed size manifest, #2138)
 */

import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const _require = createRequire(import.meta.url);
let _esbuild = null;
let _acorn = null;
let _MagicString = null;
let _terser = null;

function getEsbuild() {
    if (!_esbuild) _esbuild = _require('esbuild');
    return _esbuild;
}

function getAcorn() {
    if (!_acorn) _acorn = _require('acorn');
    return _acorn;
}

function getMagicString() {
    if (!_MagicString) {
        const mod = _require('magic-string');
        _MagicString = mod.default || mod;
    }
    return _MagicString;
}

async function getTerser() {
    if (!_terser) _terser = await import('terser');
    return _terser;
}

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const PROJECT_DIR = path.resolve(SCRIPT_DIR, '..');
export const DEFAULT_STATIC_DIR = path.join(PROJECT_DIR, 'python/djust/static/djust');
export const DEFAULT_SRC_DIR = path.join(DEFAULT_STATIC_DIR, 'src');

const MODULE_FILE_RE = /^\d.*\.(?:js|ts)$/;

/**
 * Compile a single client source module (`.ts` via esbuild, `.js` pass-through).
 * Shared by build-client.mjs, check-bundle-init-order.mjs, check-cross-iife-refs.mjs,
 * and coverage instrumentation so every tool sees identical JS output.
 */
export function compileSourceModule(absPath, fsImpl = fs) {
    const raw = fsImpl.readFileSync(absPath, 'utf8');
    if (!absPath.endsWith('.ts')) {
        return { code: raw, map: null, isTs: false };
    }
    const result = getEsbuild().transformSync(raw, {
        loader: 'ts',
        target: 'es2022',
        format: 'esm',
        sourcemap: 'external',
        sourcesContent: true,
        sourcefile: absPath,
        legalComments: 'inline',
    });
    return {
        code: result.code,
        map: result.map ? JSON.parse(result.map) : null,
        isTs: true,
    };
}

/**
 * Discover numbered client source modules (`[0-9]*.{js,ts}`) in deterministic
 * lexicographic order. Fails loudly if a module exists as both `.js` and `.ts`.
 */
export function discoverModules(srcDir) {
    if (!fs.existsSync(srcDir)) return [];
    const entries = fs.readdirSync(srcDir).filter((name) => MODULE_FILE_RE.test(name)).sort();
    const stems = new Map();
    for (const name of entries) {
        const stem = name.replace(/\.(?:js|ts)$/, '');
        if (stems.has(stem)) {
            throw new Error(
                `Duplicate client module stem "${stem}": both ${stems.get(stem)} and ${name} exist in ${srcDir}`
            );
        }
        stems.set(stem, name);
    }
    return entries;
}

/**
 * Load `CHUNK_SPECS` from the typed TypeScript manifest `src/chunk-manifest.ts`
 * using esbuild (no runtime ts-node/tsx needed).
 */
export function loadChunkSpecs(srcDir = DEFAULT_SRC_DIR) {
    const manifestPath = path.join(srcDir, 'chunk-manifest.ts');
    const source = fs.readFileSync(manifestPath, 'utf8');
    const transformed = getEsbuild().transformSync(source, {
        loader: 'ts',
        target: 'es2022',
        format: 'cjs',
        sourcefile: manifestPath,
    });
    const mod = { exports: {} };
    const fn = new Function('exports', 'module', transformed.code);
    fn(mod.exports, mod);
    const specs = mod.exports.CHUNK_SPECS;
    if (!Array.isArray(specs) || specs.length === 0) {
        throw new Error(`Invalid CHUNK_SPECS in ${manifestPath}`);
    }
    return specs;
}

/**
 * Guardrail (#953): fail if test-only `_helpers.js` content leaks into any bundle.
 */
function assertNoTestHelpers(content, label) {
    if (content.includes('Shared JSDOM test helpers') || content.includes("from './_helpers.js'")) {
        throw new Error(
            `tests/js/_helpers.js content found in ${label} (a source module under src/ is importing test-only helpers)`
        );
    }
}

/**
 * Collect every identifier name bound by an ESTree pattern node.
 */
function collectPatternNames(pattern, out) {
    if (!pattern) return;
    switch (pattern.type) {
        case 'Identifier':
            out.add(pattern.name);
            break;
        case 'AssignmentPattern':
            collectPatternNames(pattern.left, out);
            break;
        case 'RestElement':
            collectPatternNames(pattern.argument, out);
            break;
        case 'ArrayPattern':
            for (const el of pattern.elements) {
                if (el) collectPatternNames(el, out);
            }
            break;
        case 'ObjectPattern':
            for (const prop of pattern.properties) {
                if (prop.type === 'RestElement') collectPatternNames(prop.argument, out);
                else collectPatternNames(prop.value, out);
            }
            break;
        default:
            break;
    }
}

/**
 * Collect hoisted `var` / `FunctionDeclaration` names in a function/program scope.
 */
function collectHoistedBindings(node, out) {
    if (!node || typeof node !== 'object') return;
    if (node.type === 'VariableDeclaration' && node.kind === 'var') {
        for (const decl of node.declarations) collectPatternNames(decl.id, out);
        return;
    }
    if (node.type === 'FunctionDeclaration' && node.id) {
        out.add(node.id.name);
        return;
    }
    if (
        node.type === 'FunctionExpression' ||
        node.type === 'ArrowFunctionExpression' ||
        node.type === 'ClassDeclaration' ||
        node.type === 'ClassExpression'
    ) {
        return;
    }
    for (const key of Object.keys(node)) {
        if (key === 'start' || key === 'end' || key === 'loc') continue;
        const val = node[key];
        if (Array.isArray(val)) {
            for (const child of val) collectHoistedBindings(child, out);
        } else if (val && typeof val.type === 'string') {
            collectHoistedBindings(val, out);
        }
    }
}

/**
 * Collect block-scoped (`let`/`const`/`class`/`function`) bindings in a block body.
 */
function collectBlockBindings(statements, out) {
    if (!Array.isArray(statements)) return;
    for (const stmt of statements) {
        if (!stmt) continue;
        if (stmt.type === 'VariableDeclaration' && stmt.kind !== 'var') {
            for (const decl of stmt.declarations) collectPatternNames(decl.id, out);
        } else if ((stmt.type === 'ClassDeclaration' || stmt.type === 'FunctionDeclaration') && stmt.id) {
            out.add(stmt.id.name);
        }
    }
}

/**
 * Scope-aware AST rewriter for chunk core bindings (#4007, #4526).
 *
 * Replaces the brittle Perl regex with an Acorn + MagicString AST rewrite that
 * rewrites ONLY unbound free Identifier references matching `bridgedNames` to
 * `__djScope.<name>`, never corrupting strings, comments, member properties,
 * object keys, or shadowed local bindings.
 */
export function rewriteChunkScopeRefs(code, bridgedNames) {
    if (!bridgedNames || bridgedNames.length === 0) return code;
    const targetSet = new Set(bridgedNames);
    const ast = getAcorn().parse(code, { ecmaVersion: 2022, sourceType: 'script', ranges: true });
    const MagicStringCtor = getMagicString();
    const ms = new MagicStringCtor(code);

    const scopes = [];
    function isBound(name) {
        for (let i = scopes.length - 1; i >= 0; i--) {
            if (scopes[i].has(name)) return true;
        }
        return false;
    }

    function walk(node, parent, parentKey) {
        if (!node || typeof node !== 'object') return;

        // Skip non-reference identifier positions
        if (node.type === 'Identifier') {
            if (
                (parent && parent.type === 'MemberExpression' && parentKey === 'property' && !parent.computed) ||
                (parent && parent.type === 'Property' && parentKey === 'key' && !parent.computed && !parent.shorthand) ||
                (parent && parent.type === 'MethodDefinition' && parentKey === 'key' && !parent.computed) ||
                (parent && parent.type === 'PropertyDefinition' && parentKey === 'key' && !parent.computed) ||
                (parent && (parent.type === 'LabeledStatement' || parent.type === 'BreakStatement' || parent.type === 'ContinueStatement') && parentKey === 'label') ||
                (parent && parent.type === 'VariableDeclarator' && parentKey === 'id') ||
                (parent && (parent.type === 'FunctionDeclaration' || parent.type === 'FunctionExpression' || parent.type === 'ClassDeclaration' || parent.type === 'ClassExpression') && parentKey === 'id') ||
                (parent && parent.type === 'CatchClause' && parentKey === 'param') ||
                (parent && parent.type === 'MetaProperty')
            ) {
                return;
            }
            if (targetSet.has(node.name) && !isBound(node.name)) {
                if (parent && parent.type === 'Property' && parent.shorthand && parentKey === 'value') {
                    ms.overwrite(node.start, node.end, `${node.name}: __djScope.${node.name}`);
                } else {
                    ms.overwrite(node.start, node.end, `__djScope.${node.name}`);
                }
            }
            return;
        }

        // Skip shorthand key (value handles the replacement)
        if (node.type === 'Property' && node.shorthand) {
            walk(node.value, node, 'value');
            return;
        }

        // Destructuring LHS: only walk defaults / computed keys, not bound names
        if (node.type === 'VariableDeclarator') {
            walkPatternExpressions(node.id);
            if (node.init) walk(node.init, node, 'init');
            return;
        }
        if (node.type === 'AssignmentExpression' && node.left.type !== 'Identifier' && node.left.type !== 'MemberExpression') {
            walkPatternExpressions(node.left);
            walk(node.right, node, 'right');
            return;
        }

        // Program / Function scope
        if (
            node.type === 'Program' ||
            node.type === 'FunctionDeclaration' ||
            node.type === 'FunctionExpression' ||
            node.type === 'ArrowFunctionExpression'
        ) {
            const scope = new Set();
            if (node.type === 'FunctionExpression' && node.id) scope.add(node.id.name);
            if (Array.isArray(node.params)) {
                for (const p of node.params) {
                    collectPatternNames(p, scope);
                    walkPatternExpressions(p);
                }
            }
            if (node.type === 'Program') {
                collectHoistedBindings(node, scope);
                collectBlockBindings(node.body, scope);
            } else {
                collectHoistedBindings(node.body, scope);
                if (node.body && node.body.type === 'BlockStatement') {
                    collectBlockBindings(node.body.body, scope);
                }
            }
            scopes.push(scope);
            if (node.type === 'Program') {
                for (const stmt of node.body) walk(stmt, node, 'body');
            } else {
                walk(node.body, node, 'body');
            }
            scopes.pop();
            return;
        }

        if (node.type === 'BlockStatement') {
            const scope = new Set();
            collectBlockBindings(node.body, scope);
            scopes.push(scope);
            for (const stmt of node.body) walk(stmt, node, 'body');
            scopes.pop();
            return;
        }

        if (node.type === 'CatchClause') {
            const scope = new Set();
            if (node.param) {
                collectPatternNames(node.param, scope);
                walkPatternExpressions(node.param);
            }
            scopes.push(scope);
            walk(node.body, node, 'body');
            scopes.pop();
            return;
        }

        if (node.type === 'ForStatement' || node.type === 'ForInStatement' || node.type === 'ForOfStatement') {
            const scope = new Set();
            const decl = node.init || node.left;
            if (decl && decl.type === 'VariableDeclaration' && decl.kind !== 'var') {
                for (const d of decl.declarations) collectPatternNames(d.id, scope);
            }
            scopes.push(scope);
            for (const key of Object.keys(node)) {
                if (key === 'start' || key === 'end' || key === 'loc') continue;
                const val = node[key];
                if (Array.isArray(val)) {
                    for (const child of val) walk(child, node, key);
                } else if (val && typeof val.type === 'string') {
                    walk(val, node, key);
                }
            }
            scopes.pop();
            return;
        }

        if (node.type === 'ClassExpression' && node.id) {
            const scope = new Set([node.id.name]);
            scopes.push(scope);
            if (node.superClass) walk(node.superClass, node, 'superClass');
            walk(node.body, node, 'body');
            scopes.pop();
            return;
        }

        for (const key of Object.keys(node)) {
            if (key === 'start' || key === 'end' || key === 'loc') continue;
            const val = node[key];
            if (Array.isArray(val)) {
                for (const child of val) walk(child, node, key);
            } else if (val && typeof val.type === 'string') {
                walk(val, node, key);
            }
        }
    }

    function walkPatternExpressions(pattern) {
        if (!pattern) return;
        switch (pattern.type) {
            case 'AssignmentPattern':
                walkPatternExpressions(pattern.left);
                walk(pattern.right, pattern, 'right');
                break;
            case 'RestElement':
                walkPatternExpressions(pattern.argument);
                break;
            case 'ArrayPattern':
                for (const el of pattern.elements) if (el) walkPatternExpressions(el);
                break;
            case 'ObjectPattern':
                for (const prop of pattern.properties) {
                    if (prop.type === 'RestElement') walkPatternExpressions(prop.argument);
                    else {
                        if (prop.computed) walk(prop.key, prop, 'key');
                        walkPatternExpressions(prop.value);
                    }
                }
                break;
            default:
                break;
        }
    }

    walk(ast, null, null);
    return ms.toString();
}

/**
 * Deterministic gzip (mtime=0 in the 10-byte gzip header) so repeated builds
 * produce byte-identical `.gz` files without requiring the system `gzip` CLI.
 */
function deterministicGzip(buf) {
    const gz = zlib.gzipSync(buf, { level: 9 });
    // Clear bytes 4..7 (MTIME) and set OS byte 9 to 3 (Unix) for determinism.
    gz[4] = 0;
    gz[5] = 0;
    gz[6] = 0;
    gz[7] = 0;
    gz[9] = 3;
    return gz;
}

/**
 * Minify via esbuild (syntax optimization) + Terser (multi-pass compression
 * and full identifier mangling WITHOUT `--keep-fnames`), emit dev-only
 * `.min.js.map` (no `//# sourceMappingURL=` per #2662), and emit `.gz` / `.br`.
 */
async function minifyAndCompress(inputPath) {
    const source = fs.readFileSync(inputPath, 'utf8');
    const outputMin = inputPath.replace(/\.js$/, '.min.js');
    const outputMap = `${outputMin}.map`;
    const baseName = path.basename(inputPath);

    // Stage 1: esbuild syntax optimization & ES2022 lowering
    const esb = await getEsbuild().transform(source, {
        loader: 'js',
        target: 'es2022',
        minifySyntax: true,
        minifyWhitespace: false,
        minifyIdentifiers: false,
        sourcemap: 'external',
        sourcesContent: true,
        sourcefile: baseName,
        legalComments: 'none',
    });

    // Stage 2: Terser multi-pass compress + full identifier mangle (no --keep-fnames)
    const { minify: terserMinify } = await getTerser();
    const min = await terserMinify(
        { [baseName]: esb.code },
        {
            ecma: 2022,
            compress: {
                passes: 3,
                ecma: 2022,
                drop_debugger: true,
            },
            mangle: true,
            keep_fnames: false,
            format: {
                comments: false,
                ecma: 2022,
            },
            sourceMap: {
                content: esb.map,
                includeSources: true,
                root: './',
            },
        },
    );

    if (!min.code) {
        throw new Error(`Minification produced empty output for ${baseName}`);
    }

    // Write minified JS with NO `//# sourceMappingURL=` comment (#2662).
    const minBuf = Buffer.from(min.code, 'utf8');
    fs.writeFileSync(outputMin, minBuf);
    if (min.map) {
        const mapStr = typeof min.map === 'string' ? min.map : JSON.stringify(min.map);
        fs.writeFileSync(outputMap, mapStr, 'utf8');
    }

    const gzBuf = deterministicGzip(minBuf);
    fs.writeFileSync(`${outputMin}.gz`, gzBuf);

    const brBuf = zlib.brotliCompressSync(minBuf, {
        params: {
            [zlib.constants.BROTLI_PARAM_QUALITY]: 11,
            [zlib.constants.BROTLI_PARAM_MODE]: zlib.constants.BROTLI_MODE_TEXT,
        },
    });
    fs.writeFileSync(`${outputMin}.br`, brBuf);

    console.log(
        `  minified ${baseName} → ${path.basename(outputMin)} (${minBuf.length} raw, ${gzBuf.length} gz, ${brBuf.length} br)`
    );
    return {
        rawBytes: minBuf.length,
        gzBytes: gzBuf.length,
        brBytes: brBuf.length,
    };
}

/**
 * Write `client-sizes.json` (#2138). Preserves both load-bearing guards tested
 * by `tests/test_client_size_manifest_2138.py`:
 *   - Guard 1: missing `client.min.js.gz` skips cleanly (exit 0) and preserves
 *     the existing manifest.
 *   - Guard 2: any zero measurement refuses to overwrite (throws / exit 1) and
 *     preserves the existing manifest.
 */
export function writeSizeManifest({
    staticDir = DEFAULT_STATIC_DIR,
    srcDir = DEFAULT_SRC_DIR,
    chunkSpecs = null,
} = {}) {
    const manifestPath = path.join(staticDir, 'client-sizes.json');
    const clientMinGzPath = path.join(staticDir, 'client.min.js.gz');
    if (!fs.existsSync(clientMinGzPath)) {
        console.error('  sizes → SKIPPED (no client.min.js.gz; needs esbuild/terser + gzip)');
        console.error('          keeping the existing manifest rather than zeroing it');
        return { skipped: true };
    }

    const modulesList = discoverModules(srcDir);
    const modules = modulesList.length;
    const tsModules = modulesList.filter((m) => m.endsWith('.ts')).length;
    const jsModules = modules - tsModules;

    const minRaw = fs.statSync(path.join(staticDir, 'client.min.js')).size;
    const rawBuf = fs.readFileSync(path.join(staticDir, 'client.js'));
    const raw = rawBuf.length;
    const minGz = fs.statSync(clientMinGzPath).size;
    const gz = deterministicGzip(rawBuf).length;

    const checkVals = { min_raw: minRaw, raw, modules, min_gz: minGz, gz };
    for (const [k, v] of Object.entries(checkVals)) {
        if (!v || v === 0) {
            throw new Error(
                `refusing to write a size manifest with a zero measurement (${Object.entries(checkVals)
                    .map(([kk, vv]) => `${kk}=${vv}`)
                    .join(' ')})`
            );
        }
    }

    const coreMinGzPath = path.join(staticDir, 'client-core.min.js.gz');
    if (!fs.existsSync(coreMinGzPath)) {
        throw new Error('client-core.min.js.gz missing although client.min.js.gz was built');
    }
    const coreGz = fs.statSync(coreMinGzPath).size;
    const coreRaw = fs.statSync(path.join(staticDir, 'client-core.min.js')).size;

    const specs = chunkSpecs || loadChunkSpecs(srcDir);
    const chunkDir = path.join(staticDir, 'chunks');
    const chunksObj = {};
    let chunkGzTotal = 0;
    const round1 = (b) => Math.round((b / 1024) * 10) / 10;

    for (const spec of specs) {
        const cgzPath = path.join(chunkDir, `${spec.name}.min.js.gz`);
        if (!fs.existsSync(cgzPath)) {
            throw new Error(`chunks/${spec.name}.min.js.gz missing`);
        }
        const cgz = fs.statSync(cgzPath).size;
        chunkGzTotal += cgz;
        chunksObj[spec.name] = {
            artifact: `chunks/${spec.name}.min.js.gz`,
            modules: spec.modules.join(' '),
            bytes: cgz,
            kb: round1(cgz),
        };
    }

    const manifest = {
        _comment:
            'GENERATED by scripts/build-client.mjs (via scripts/build-client.sh) — do not edit. The single measured source for every client-size claim in prose (#2138). Committed because the .gz artifacts are gitignored, so a fresh clone would otherwise have nothing to check against.',
        pipeline: 'typescript+esbuild',
        shipped: {
            artifact: 'client.min.js.gz',
            bytes: minGz,
            kb: round1(minGz),
            note: "The FULL bundle: every module, no chunk loading. What client.min.js serves and what DJUST_CONFIG['client_bundle'] = 'full' injects. A claim about it may carry <!-- size-claim: full --> (the default marker).",
        },
        core: {
            artifact: 'client-core.min.js.gz',
            bytes: coreGz,
            kb: round1(coreGz),
            minified_raw_bytes: coreRaw,
            note: 'The default injected bundle (#4007): every module except the chunks below. A page downloads this plus only the chunks it uses. Claims about it need <!-- size-claim: core --> on the line.',
        },
        chunks: chunksObj,
        chunks_total_kb: round1(chunkGzTotal),
        minified_raw: { artifact: 'client.min.js', bytes: minRaw },
        unminified: {
            artifact: 'client.js',
            bytes: raw,
            gz_bytes: gz,
            gz_kb: round1(gz),
            modules,
            ts_modules: tsModules,
            js_modules: jsModules,
            note: 'A build INPUT, not a deliverable. Claims about it need <!-- size-claim: unminified --> on the line.',
        },
    };

    fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + '\n', 'utf8');
    console.log(
        `  sizes → client-sizes.json (full ${round1(minGz)} KB gz, core ${round1(coreGz)} KB gz, ${tsModules} TS / ${jsModules} JS modules)`
    );
    return { skipped: false, manifest };
}

/**
 * Full build entrypoint.
 */
export async function buildClient({
    staticDir = DEFAULT_STATIC_DIR,
    srcDir = DEFAULT_SRC_DIR,
} = {}) {
    const chunkSpecs = loadChunkSpecs(srcDir);
    const chunkModules = new Set(chunkSpecs.flatMap((s) => s.modules));
    const moduleFiles = discoverModules(srcDir);

    if (moduleFiles.length === 0) {
        throw new Error(`No client source modules found in ${srcDir}`);
    }

    // Compile every numbered module once (TS via esbuild, JS pass-through).
    const compiled = new Map();
    let tsCount = 0;
    for (const file of moduleFiles) {
        const res = compileSourceModule(path.join(srcDir, file));
        if (res.isTs) tsCount++;
        compiled.set(file, res.code);
    }

    // 1. Full bundle: client.js / client.min.js
    const fullOut = path.join(staticDir, 'client.js');
    const fullParts = [';(function () {\n'];
    for (const file of moduleFiles) {
        fullParts.push(compiled.get(file));
    }
    fullParts.push("\nwindow.djust._clientBundle = window.djust._clientBundle || 'full';\n");
    fullParts.push('})();\n');
    const fullCode = fullParts.join('');
    assertNoTestHelpers(fullCode, 'client.js');
    fs.writeFileSync(fullOut, fullCode, 'utf8');
    console.log(
        `Built client.js from ${moduleFiles.length} modules (${tsCount} TS, ${moduleFiles.length - tsCount} JS; ${Buffer.byteLength(fullCode)} bytes, esbuild pipeline)`
    );
    await minifyAndCompress(fullOut);

    // 2. Core bundle: client-core.js / client-core.min.js
    const coreOut = path.join(staticDir, 'client-core.js');
    const coreParts = [';(function () {\n'];
    let coreCount = 0;
    for (const file of moduleFiles) {
        if (!chunkModules.has(file)) {
            coreParts.push(compiled.get(file));
            coreCount++;
        }
    }
    coreParts.push("\nwindow.djust._clientBundle = window.djust._clientBundle || 'core';\n");
    coreParts.push(
        "if (window.djust._clientBundle === 'core' && window.djust._exposeChunkScope) window.djust._exposeChunkScope();\n"
    );
    coreParts.push('})();\n');
    const coreCode = coreParts.join('');
    assertNoTestHelpers(coreCode, 'client-core.js');
    fs.writeFileSync(coreOut, coreCode, 'utf8');
    console.log(`Built client-core.js from ${coreCount} core modules (${Buffer.byteLength(coreCode)} bytes)`);
    await minifyAndCompress(coreOut);

    // 3. On-demand chunks: chunks/<name>.js / .min.js
    const chunkDir = path.join(staticDir, 'chunks');
    fs.mkdirSync(chunkDir, { recursive: true });
    for (const existing of fs.readdirSync(chunkDir)) {
        if (/\.(?:js|gz|br|map)$/.test(existing)) {
            fs.unlinkSync(path.join(chunkDir, existing));
        }
    }

    for (const spec of chunkSpecs) {
        const modBodies = [];
        for (const modName of spec.modules) {
            if (!compiled.has(modName)) {
                throw new Error(`Chunk "${spec.name}" names missing module "${modName}"`);
            }
            modBodies.push(compiled.get(modName));
        }
        let body = modBodies.join('\n');
        if (spec.bridgedScope.length > 0) {
            body = rewriteChunkScopeRefs(body, spec.bridgedScope);
        }
        const chunkOut = path.join(chunkDir, `${spec.name}.js`);
        const lines = [
            `// djust client chunk "${spec.name}" (#4007): GENERATED by scripts/build-client.mjs from ${spec.modules.join(' ')}.`,
            '// Loaded by the core bundle (client-core.js) when the page needs it.',
            ';(function () {',
            `if (!window.djust || typeof window.djust._chunkShouldRun !== 'function' || !window.djust._chunkShouldRun('${spec.name}')) return;`,
        ];
        if (spec.bridgedScope.length > 0) {
            lines.push('const __djScope = window.djust._chunkScope;');
        }
        lines.push(body);
        lines.push(`window.djust._chunkReady('${spec.name}');`);
        lines.push('})();\n');
        const chunkCode = lines.join('\n');
        assertNoTestHelpers(chunkCode, `chunks/${spec.name}.js`);
        fs.writeFileSync(chunkOut, chunkCode, 'utf8');
        console.log(`Built chunks/${spec.name}.js (${Buffer.byteLength(chunkCode)} bytes)`);
        await minifyAndCompress(chunkOut);
    }

    // 4. Debug panel (unminified, served only under DEBUG)
    const debugSrcDir = path.join(srcDir, 'debug');
    const debugOut = path.join(staticDir, 'debug-panel.js');
    if (fs.existsSync(debugSrcDir)) {
        const debugFiles = discoverModules(debugSrcDir);
        const debugCode = debugFiles
            .map((f) => compileSourceModule(path.join(debugSrcDir, f)).code)
            .join('');
        fs.writeFileSync(debugOut, debugCode, 'utf8');
        console.log(
            `Built debug-panel.js from ${debugFiles.length} modules (${Buffer.byteLength(debugCode)} bytes)`
        );
    }

    // 5. Write client-sizes.json manifest
    writeSizeManifest({ staticDir, srcDir, chunkSpecs });
}

// CLI execution
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
    const args = process.argv.slice(2);
    if (args.includes('--write-size-manifest-only')) {
        const staticIdx = args.indexOf('--static-dir');
        const srcIdx = args.indexOf('--src-dir');
        const staticDir = staticIdx !== -1 ? path.resolve(args[staticIdx + 1]) : DEFAULT_STATIC_DIR;
        const srcDir = srcIdx !== -1 ? path.resolve(args[srcIdx + 1]) : DEFAULT_SRC_DIR;
        try {
            writeSizeManifest({ staticDir, srcDir });
        } catch (err) {
            console.error(`ERROR: ${err.message}`);
            process.exit(1);
        }
    } else {
        buildClient().catch((err) => {
            console.error(`ERROR: ${err.stack || err.message}`);
            process.exit(1);
        });
    }
}
