/** data-table.js sends the user's column order and choice; the server draws them. */
import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { describe, expect, it } from 'vitest';

const script = readFileSync('python/djust/components/static/djust_components/data-table.js', 'utf8');

function table() {
    const th = key => `<th draggable="true" data-col-key="${key}">${key}</th>`;
    const box = key => `<input type="checkbox" checked data-col-key="${key}">`;
    const dom = new JSDOM(`<div class="data-table-wrapper" data-reorderable="true" data-reorder-event="r"
        data-visibility-event="v"><button class="data-table-visibility-btn"></button>
        <div class="data-table-visibility-menu">${box('a')}${box('b')}${box('c')}</div>
        <table class="data-table"><thead><tr><th></th><th colspan="2">G</th></tr>
        <tr>${th('a')}${th('b')}${th('c')}</tr></thead>
        <tbody><tr><td>1</td><td>2</td><td>3</td></tr></tbody></table>
        <button class="data-table-reorder-trigger" hidden></button>
        <button class="data-table-visibility-trigger" hidden></button></div>`, {runScripts: 'outside-only'});
    const { document } = dom.window;
    const sent = [];
    document.addEventListener('click', e => {
        if (e.target.className.endsWith('-trigger')) sent.push([e.target.className, e.target.getAttribute('dj-value-value')]);
    });
    dom.window.eval(script);
    dom.window.document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
    const fire = (type, key) => {
        const event = new dom.window.Event(type, {bubbles: true, cancelable: true});
        event.dataTransfer = {setData() {}};
        document.querySelector(`th[data-col-key="${key}"]`).dispatchEvent(event);
    };
    return {dom, document, sent, fire};
}

describe('data-table.js columns', () => {
    it.each([['a', 'c', 'b,c,a'], ['c', 'a', 'c,a,b']])('dropping %s on %s sends %s', (from, to, order) => {
        const t = table();
        const before = t.document.querySelector('table').innerHTML;
        for (const [type, key] of [['dragstart', from], ['dragover', to], ['drop', to], ['dragend', from]]) t.fire(type, key);
        expect(t.sent).toEqual([['data-table-reorder-trigger', order]]);
        expect(t.document.querySelector('table').innerHTML.replace(/ (style|class)=""/g, '')).toBe(before);
    });

    it('unticking a column sends the ones left and hides nothing itself', () => {
        const t = table();
        const box = t.document.querySelector('input[data-col-key="b"]');
        box.checked = false;
        box.dispatchEvent(new t.dom.window.Event('change', {bubbles: true}));
        expect(t.sent).toEqual([['data-table-visibility-trigger', 'a,c']]);
        expect(t.document.querySelector('th[data-col-key="b"]').style.display).toBe('');
    });
});
