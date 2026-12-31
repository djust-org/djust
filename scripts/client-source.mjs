#!/usr/bin/env node
/**
 * The browser client's source modules as plain JavaScript (#4526).
 *
 * The modules in python/djust/static/djust/src/ are TypeScript. Types are
 * REMOVED here, never compiled: amaro (the type stripper Node itself uses)
 * blanks each annotation and the blanks are closed up, so the output is the
 * code as written, on the same lines. Syntax that would need code generation
 * (enums, namespaces, parameter properties) is an error, which keeps it that
 * way.
 *
 * Used by the build (scripts/build-client.sh), the two bundle checks and the
 * tests that read a source module.
 *
 *   node scripts/client-source.mjs <src dir> <out dir>
 *
 * writes every module, and those in debug/, to <out dir> under its own name.
 */
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const MODULE = /^[0-9].*\.(ts|js)$/;

/** Whether `name` is a bundle module: numbered, `.ts`, or `.js` for a fragment. */
export const isClientModule = (name) => MODULE.test(name);

let transformSync = null;
try {
    ({ transformSync } = await import('amaro'));
} catch (_e) {
    // Reported when a .ts module is read: `.js`-only trees (tests) need nothing.
}

/** The module file names of `dir`, in bundle order. */
export function clientModules(dir) {
    return fs.readdirSync(dir).filter(isClientModule).sort();
}

/** An opening parenthesis (not a call's) followed by a plain name. */
const ASSERTED = /(?<![\w$)\]])\(([\w$]+(?:\.[\w$]+)*)$/;

/**
 * `line` without the blanks that stand where `typed` had an annotation, so the
 * readable bundles look hand-written. Only the characters the stripper blanked
 * go, so a string's own spaces are safe.
 */
function closeGaps(line, typed) {
    if (line === typed || line.length !== typed.length) return line;
    let out = '';
    let i = 0;
    while (i < line.length) {
        if (line[i] !== ' ' || typed[i] === ' ') {
            out += line[i++];
            continue;
        }
        // From here to the last blanked character of this run of spaces.
        let end = i;
        for (let j = i; j < line.length && line[j] === ' '; j++) {
            if (typed[j] !== ' ') end = j + 1;
        }
        i = end;
        // `(this: T, x)` leaves a space after the `(`.
        while (out.endsWith('(') && line[i] === ' ') i++;
        // `x as T;` leaves a space before the `;`.
        if (out.trim() && out.endsWith(' ') && /[\s;,.)\]}]/.test(line[i] ?? ' ')) out = out.trimEnd();
        // `(x as T).y`: parentheses that only held the assertion.
        if (line[i] === ')' && /[.[]/.test(line[i + 1] ?? '') && ASSERTED.test(out)) {
            out = out.replace(ASSERTED, '$1');
            i++;
        }
    }
    return out.trim() ? out : '';
}

/** `code` without its types. */
export function stripTypes(code, name = 'module.ts') {
    if (!transformSync) {
        throw new Error('amaro is not installed: run `npm ci` before building the client');
    }
    let out;
    try {
        out = transformSync(code, { mode: 'strip-only' }).code;
    } catch (e) {
        throw new Error(`${name}: ${e.message}`, { cause: e });
    }
    const before = code.split('\n');
    return out.split('\n').map((line, i) => closeGaps(line, before[i])).join('\n');
}

/** The JavaScript of one source module. */
export function readClientSource(file) {
    const code = fs.readFileSync(file, 'utf8');
    return file.endsWith('.ts') ? stripTypes(code, path.basename(file)) : code;
}

function main([srcDir, outDir]) {
    if (!srcDir || !outDir) {
        console.error('usage: client-source.mjs <src dir> <out dir>');
        process.exit(2);
    }
    for (const sub of ['', 'debug']) {
        const from = path.join(srcDir, sub);
        if (!fs.existsSync(from)) continue;
        const to = path.join(outDir, sub);
        fs.mkdirSync(to, { recursive: true });
        for (const name of clientModules(from)) {
            fs.writeFileSync(path.join(to, name), readClientSource(path.join(from, name)));
        }
    }
}

if (process.argv[1] && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href) {
    try {
        main(process.argv.slice(2));
    } catch (e) {
        console.error(`ERROR: ${e.message}`);
        process.exit(1);
    }
}
