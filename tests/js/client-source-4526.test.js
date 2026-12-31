/** The build removes types without changing the code (#4526). */
import { describe, it, expect } from 'vitest';
import { readdirSync } from 'node:fs';
import { clientModules, readClientSource, stripTypes } from '../../scripts/client-source.mjs';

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

describe('the client modules', () => {
    it.each(['', '/debug'])('src%s: only block delimiters are left in .js', (dir) => {
        const js = readdirSync(SRC + dir).filter((f) => f.endsWith('.js'));
        for (const name of js) expect(name).toMatch(/-guard(-open|-close)?\.js$/);
        expect(clientModules(SRC + dir).length).toBeGreaterThan(20);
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
