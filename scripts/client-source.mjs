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
 * The modules are ES modules. The build does not run a bundler: it puts them in
 * one function, in file-name order, so an import only has to name something that
 * another module declares there. `import` and `export` are therefore removed as
 * well, and a name may be declared once only across the modules.
 *
 * Used by the build (scripts/build-client.sh), the two bundle checks and the
 * tests that read a source module.
 *
 *   node scripts/client-source.mjs <src dir> <out dir>
 *
 * writes every module, and those in debug/, to <out dir> under its own name,
 * and what each one imports to <out dir>/imports.txt ("<module> <from> <name>").
 */
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const MODULE = /^[0-9].*\.(ts|js)$/;

/** Whether `name` is a bundle module: numbered, `.ts`, or `.js` for a fragment. */
export const isClientModule = (name) => MODULE.test(name);

let transformSync = null;
let parse = null;
try {
    ({ transformSync } = await import('amaro'));
} catch (_e) {
    // Reported when a .ts module is read: `.js`-only trees (tests) need nothing.
}

try {
    ({ parse } = await import('acorn'));
} catch (_e) {
    // Reported when a module with an import or export is read.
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

/**
 * `code` as a part of the shared function: `{ code, imports, declares }`, without
 * its `import` statements and `export` keywords, on the same lines. Only the forms
 * that need no bundler are allowed: `import { a } from './module.ts'` and
 * `export` before a declaration.
 */
export function unwrapModule(code, name = 'module.ts') {
    const imports = [];
    const declares = [];
    if (!parse) throw new Error('acorn is not installed: run `npm ci` before building the client');
    const fail = (node, why) => {
        throw new Error(`${name}:${node.loc.start.line}: ${why}`);
    };
    let out = '';
    let last = 0;
    const cut = (from, to) => {
        out += code.slice(last, from) + code.slice(from, to).replace(/[^\n]+/g, '');
        last = to;
    };
    const options = { ecmaVersion: 2022, sourceType: 'module', locations: true };
    for (const node of parse(code, options).body) {
        const declared = node.declaration ?? node;
        if (declared.id) declares.push(declared.id.name);
        for (const d of declared.declarations ?? []) if (d.id.name) declares.push(d.id.name);
        if (node.type === 'ImportDeclaration') {
            if (!node.source.value.startsWith('./')) fail(node, 'import only from another client module (./name.ts)');
            for (const s of node.specifiers) {
                if (s.type !== 'ImportSpecifier' || s.imported.name !== s.local.name) {
                    fail(node, 'import names as they are: import { name } from ...');
                }
                imports.push({ from: node.source.value.slice(2), name: s.local.name });
            }
            cut(node.start, node.end);
        } else if (node.type === 'ExportNamedDeclaration' && node.declaration) {
            cut(node.start, node.declaration.start);
        } else if (node.type === 'EmptyStatement') {
            cut(node.start, node.end); // what is left of an exported interface
        } else if (node.type.startsWith('Export')) {
            fail(node, 'put `export` in front of the declaration');
        }
    }
    return { code: out + code.slice(last), imports, declares };
}

const plainModule = (file) => {
    const code = fs.readFileSync(file, 'utf8');
    const name = path.basename(file);
    // A .js file (the synthetic trees in tests) may be a fragment: taken as it is.
    if (!file.endsWith('.ts')) return { code, imports: [], declares: [] };
    return unwrapModule(stripTypes(code, name), name);
};

/** The JavaScript of one source module, as it stands in the bundle. */
export const readClientSource = (file) => plainModule(file).code;

/** What one source module imports: `[{ from, name }]`. */
export const clientImports = (file) => plainModule(file).imports;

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
        let imported = '';
        const owner = new Map();
        for (const name of clientModules(from)) {
            const { code, imports, declares } = plainModule(path.join(from, name));
            fs.writeFileSync(path.join(to, name), code);
            for (const d of declares) {
                if (owner.has(d)) throw new Error(`${d} is declared in both ${owner.get(d)} and ${name}: rename one`);
                owner.set(d, name);
            }
            for (const i of imports) imported += `${name} ${i.from} ${i.name}\n`;
        }
        fs.writeFileSync(path.join(to, 'imports.txt'), imported);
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
