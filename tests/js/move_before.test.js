/**
 * Moves use the browser's `moveBefore()` where there is one: the node never
 * leaves the document, so an iframe is not reloaded and focus stays.
 *
 * jsdom has no `moveBefore()`. The stand-in below has its rules (both nodes
 * connected, the same document), and `detached` counts every node that was
 * taken out of the page by a removal or an ordinary insert. That real browsers
 * keep an iframe and the focus is tested in tests/playwright/test_move_before.py.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { JSDOM } from 'jsdom';
import fs from 'fs';

const CLIENT = fs.readFileSync('./python/djust/static/djust/client.js', 'utf-8');

function page(withMoveBefore) {
    const dom = new JSDOM('<!DOCTYPE html><html><body></body></html>', { runScripts: 'dangerously' });
    const { window } = dom;
    const seen = { moves: 0, detached: 0 };
    const { insertBefore, removeChild } = window.Node.prototype;
    window.eval(CLIENT);
    window.Node.prototype.insertBefore = function (node, ref) {
        if (node.isConnected) seen.detached++;
        return insertBefore.call(this, node, ref);
    };
    window.Node.prototype.removeChild = function (node) {
        seen.detached++;
        return removeChild.call(this, node);
    };
    if (withMoveBefore) {
        window.Element.prototype.moveBefore = function (node, ref) {
            if (!this.isConnected || !node.isConnected || (ref && ref.parentNode !== this)) {
                throw new window.DOMException('no', 'HierarchyRequestError');
            }
            seen.moves++;
            insertBefore.call(this, node, ref);
        };
    }
    return { window, document: window.document, seen, apply: window.djust._applyPatches || window.djust.applyPatches };
}

/** Items are `a`, or `[b c]`: a dj-if span around b and c. */
function build(p, items) {
    const html = items.map((item) => Array.isArray(item)
        ? `<!--dj-if id="${item[0]}"-->${item.slice(1).map(li).join('')}<!--/dj-if-->`
        : li(item)).join('\n  ');
    p.document.body.innerHTML = `<div dj-root dj-view="v"><ul dj-id="P">\n  ${html}\n</ul></div>`;
    return p.document.querySelector('ul');
}
const li = (id) => `<li dj-id="${id}">${id}</li>`;
const order = (ul) => Array.from(ul.children).map((c) => c.getAttribute('dj-id')).join('');

describe('moves with moveBefore()', () => {
    let modern;
    let old;
    beforeEach(() => {
        modern = page(true);
        old = page(false);
    });

    function both(items, patches) {
        const results = [modern, old].map((p) => {
            const ul = build(p, items);
            p.seen.moves = p.seen.detached = 0;
            expect(p.apply(JSON.parse(JSON.stringify(patches)))).not.toBe(false);
            return ul;
        });
        expect(order(results[0])).toBe(order(results[1]));
        return results[0];
    }

    it('moves a child without taking it out of the page', () => {
        const ul = both(['a', 'b', 'c', 'd'], [
            { type: 'MoveChild', path: [0], d: 'P', from: 3, to: 0, child_d: 'd' },
            { type: 'MoveChild', path: [0], d: 'P', from: 0, to: 3, child_d: 'a' },
        ]);
        expect(order(ul)).toBe('dbca');
        expect(modern.seen).toEqual({ moves: 2, detached: 0 });
        expect(old.seen.moves).toBe(0);
        expect(old.seen.detached).toBeGreaterThan(0);
    });

    it('moves a dj-if span with its markers', () => {
        const ul = both([['s1', 'a', 'b'], 'c', 'd'], [
            { type: 'MoveSubtree', id: 's1', path: [0], d: 'P', index: 2 },
        ]);
        expect(order(ul)).toBe('cdab');
        expect(modern.seen.detached).toBe(0);
        expect(ul.innerHTML).toMatch(/<!--dj-if id="s1"--><li dj-id="a">a<\/li><li dj-id="b">b<\/li><!--\/dj-if-->/);
    });

    it('moves and inserts in one batch, at any order', () => {
        // A small deterministic generator: the same cases on every run.
        let seed = 7;
        const rand = (n) => { seed = (seed * 48271) % 2147483647; return seed % n; };
        for (let round = 0; round < 60; round++) {
            const before = 'abcdefgh'.slice(0, 3 + rand(6)).split('');
            const after = before.slice();
            for (let i = after.length - 1; i > 0; i--) {
                const j = rand(i + 1);
                [after[i], after[j]] = [after[j], after[i]];
            }
            const added = 'xyz'.slice(0, rand(4)).split('');
            for (const id of added) after.splice(rand(after.length + 1), 0, id);
            const patches = after.map((id, to) => added.includes(id)
                ? { type: 'InsertChild', path: [0], d: 'P', index: to,
                    node: { tag: 'li', attrs: { 'dj-id': id }, children: [], text: null, djust_id: id } }
                : { type: 'MoveChild', path: [0], d: 'P', from: before.indexOf(id), to, child_d: id });
            const ul = both(before, patches);
            expect(order(ul)).toBe(after.join(''));
            expect(modern.seen.detached).toBe(0);
            expect(modern.seen.moves).toBe(before.length);
        }
    });

    it('falls back to an ordinary move when the browser refuses', () => {
        modern.window.Element.prototype.moveBefore = () => {
            throw new modern.window.DOMException('no', 'HierarchyRequestError');
        };
        const ul = both(['a', 'b', 'c'], [
            { type: 'MoveChild', path: [0], d: 'P', from: 2, to: 0, child_d: 'c' },
        ]);
        expect(order(ul)).toBe('cab');
    });
});
