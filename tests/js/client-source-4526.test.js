/** The build removes types without changing the code (#4526). */
import { describe, it, expect } from 'vitest';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { clientImports, clientModules, readClientSource, stripTypes, unwrapModule } from '../../scripts/client-source.mjs';

const SRC = 'python/djust/static/djust/src';

describe('stripTypes', () => {
    it.each([
        ['function f(a: string, b?: number): void {}', 'function f(a, b) {}'],
        ['const x = y as Params;', 'const x = y;'],
        ['const v = (el as HTMLInputElement).value;', 'const v = el.value;'],
        ['el!.focus();', 'el.focus();'],
        ['function g(this: Window, e: Event) {}', 'function g(e) {}'],
        ['const m = new Map<string, number>();', 'const m = new Map();'],
        ['const s = "a: string  b";', 'const s = "a: string  b";'],
        ['const s: string = "two  spaces";', 'const s = "two  spaces";'],
    ])('%s', (typed, plain) => {
        expect(stripTypes(typed)).toBe(plain);
    });

    it('keeps the parentheses of a call or a condition', () => {
        expect(stripTypes('f(x as any).y;')).toBe('f(x).y;');
        expect(stripTypes('if (x as any) y();')).toBe('if (x) y();');
    });

    it('keeps every line where it was', () => {
        const code = 'interface A {\n    b: string;\n}\nclass C {\n    declare d: A;\n}\n';
        const out = stripTypes(code).split('\n');
        expect(out).toHaveLength(code.split('\n').length);
        expect(out[3]).toBe('class C {');
        expect(out[4]).toBe('');
    });

    it('refuses syntax that would need generated code', () => {
        expect(() => stripTypes('enum Kind { A }', 'x.ts')).toThrow(/x\.ts/);
        expect(() => stripTypes('class A { constructor(private b: string) {} }')).toThrow();
    });
});

describe('unwrapModule', () => {
    it('removes imports and exports and keeps the lines', () => {
        const { code, imports, declares } = unwrapModule(
            "import {\n    a,\n    b,\n} from './01-x.ts';\nexport let c = a;\nexport async function d() { return b; }\n");
        expect(code).toBe('\n\n\n\nlet c = a;\nasync function d() { return b; }\n');
        expect(imports).toEqual([{ from: '01-x.ts', name: 'a' }, { from: '01-x.ts', name: 'b' }]);
        expect(declares).toEqual(['c', 'd']);
    });

    it('leaves the word import inside a string alone', () => {
        const code = 'const s = `\nimport { a } from "./b.ts";\nexport const c = 1;\n`;\n';
        expect(unwrapModule(code).code).toBe(code);
    });

    it.each([
        "import { a as b } from './x.ts';", "import a from './x.ts';", "import * as a from './x.ts';",
        "import { a } from 'package';", 'const a = 1; export { a };', 'export default 1;', "export * from './x.ts';",
    ])('refuses %s', (code) => {
        expect(() => unwrapModule(code, 'm.ts')).toThrow(/^m\.ts:1: /);
    });
});

describe('the build', () => {
    it('refuses a top-level name that two modules declare', () => {
        const dir = mkdtempSync(path.join(tmpdir(), 'djust-src-'));
        try {
            writeFileSync(path.join(dir, '01-a.ts'), 'export function same() {}\n');
            writeFileSync(path.join(dir, '02-b.ts'), 'function same() {}\n');
            const run = spawnSync('node', ['scripts/client-source.mjs', dir, path.join(dir, 'out')], { encoding: 'utf8' });
            expect(run.status).toBe(1);
            expect(run.stderr).toContain('same is declared in both 01-a.ts and 02-b.ts');
        } finally {
            rmSync(dir, { recursive: true });
        }
    });
});

describe('the client modules', () => {
    it.each(['', '/debug'])('src%s: every module is TypeScript', (dir) => {
        expect(readdirSync(SRC + dir).filter((f) => f.endsWith('.js'))).toEqual([]);
        expect(clientModules(SRC + dir).length).toBeGreaterThan(15);
    });

    it.each(['', '/debug'])('src%s: every import names a module and is used', (dir) => {
        for (const name of clientModules(SRC + dir)) {
            const code = readClientSource(`${SRC}${dir}/${name}`);
            for (const i of clientImports(`${SRC}${dir}/${name}`)) {
                expect(existsSync(`${SRC}${dir}/${i.from}`), `${name}: ${i.from}`).toBe(true);
                expect(new RegExp(`(?<![\\w$]|[^.]\\.)${i.name.replace(/\$/g, '\\$')}(?![\\w$])`).test(code), `${name}: ${i.name}`).toBe(true);
            }
        }
    });

    it('declares class fields, so none reaches the bundle', () => {
        // A plain `field: T;` in a class survives as `field;` and resets it.
        for (const dir of ['', '/debug']) {
            for (const name of clientModules(SRC + dir)) {
                const left = readClientSource(`${SRC}${dir}/${name}`).match(/^\s+(?!return|break|continue|debugger)[a-zA-Z_$][\w$]*;$/gm);
                expect(left, name).toBeNull();
            }
        }
    });
});
