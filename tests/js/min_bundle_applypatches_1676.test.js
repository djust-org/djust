/**
 * #1676: `ReferenceError: ie is not defined` in client.min.js only.
 *
 * Modules 00 to 20 used to sit in the double-load guard's `else { }` block, so
 * the functions they declare were scoped to that block. Later modules reached
 * them only through sloppy-mode hoisting, which shortened names do not get.
 * The build then kept every function name. Now the guard is an early `return`
 * and all modules share one function scope, so names can be shortened (#4526).
 *
 * Here: that scope stays flat, and a second copy of the client does nothing.
 * The lint of every .min.js for undeclared names, which finds the error
 * itself, is in client-chunks-4007.test.js.
 */

import { describe, it, expect } from 'vitest';
import fs from 'fs';
import { parse } from 'acorn';
import { JSDOM } from 'jsdom';

const read = (name) => fs.readFileSync(`./python/djust/static/djust/${name}`, 'utf-8');

function functionsInBlocks(code) {
    // Not simply the first statement: a coverage run puts its counters before it.
    const wrapper = parse(code, { ecmaVersion: 2022 }).body
        .find((n) => n.expression?.callee?.type === 'FunctionExpression');
    const names = [];
    const visit = (node, inBlock) => {
        if (!node || typeof node.type !== 'string') return;
        if (node.type === 'FunctionDeclaration') {
            if (inBlock) names.push(node.id.name);
            return;
        }
        if (/Function|Class/.test(node.type)) return;
        for (const child of Object.values(node).flat()) visit(child, inBlock || node.type === 'BlockStatement');
    };
    for (const statement of wrapper.expression.callee.body.body) visit(statement, false);
    return names;
}

describe('all client modules share one function scope (#1676, #4526)', () => {
    it.each(['client.js', 'client-core.js'])('%s declares no shared function inside a block', (name) => {
        expect(functionsInBlocks(read(name))).toEqual([]);
    });

    it('the check sees a function inside a guard block', () => {
        expect(functionsInBlocks('(function () { if (a) {} else { function f() {} } })();')).toEqual(['f']);
    });
});

describe('a second copy of the client on the page', () => {
    it.each(['client.js', 'client.min.js', 'client-core.min.js'])('%s adds no listener and replaces nothing', (name) => {
        const { window } = new JSDOM('<!DOCTYPE html><body></body>', { runScripts: 'dangerously', url: 'http://localhost/' });
        window.console.log = () => {};
        window.eval(read(name));
        const before = { ...window.djust };
        let added = 0;
        const add = window.EventTarget.prototype.addEventListener;
        window.EventTarget.prototype.addEventListener = function (...args) { added += 1; return add.apply(this, args); };
        window.eval(read(name));
        expect(added).toBe(0);
        const changed = Object.keys(window.djust).filter((key) => window.djust[key] !== before[key]);
        expect(changed).toEqual([]);
        window.close();
    });
});
