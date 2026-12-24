/**
 * An unticked lone checkbox has no entry in FormData, so a form that only
 * submits (no dj-change on the box) could never save the untick: the server
 * merged the fields it got and kept the stored `true`.
 */
import { describe, expect, it } from 'vitest';
import { anyArgs, param, setup, strict, submit } from './_form_events_harness.js';

const page = boxes => `<form id="f" dj-submit="save"><input name="title" value="Hi">${boxes}</form>`;
const send = async (boxes, contract) => {
    const t = setup(page(boxes), {save: contract});
    submit(t.win, t.$('form'));
    await t.settle();
    expect(t.errors()).toEqual([]);
    return t.sent().at(-1).params;
};

describe('dj-submit: an unticked lone checkbox', () => {
    it('is an empty value for a catch-all handler', async () => {
        expect(await send('<input type="checkbox" name="news">', anyArgs())).toEqual({title: 'Hi', news: ''});
    });

    it('is sent as before when ticked', async () => {
        expect(await send('<input type="checkbox" name="news" checked>', anyArgs())).toEqual({title: 'Hi', news: 'on'});
    });

    it('leaves a handler that names the field its own default', async () => {
        const optional = (name, type) => param(name, type, 'positional_or_keyword', false);
        const box = '<input type="checkbox" name="news">';
        expect(await send(box, strict(optional('news', 'str')))).toEqual({});
        expect(await send(box, strict(optional('news', 'str'), param('rest', 'Any', 'var_keyword', false))))
            .toEqual({title: 'Hi'});
    });

    it('is not sent when it is disabled, and a group stays a list', async () => {
        expect(await send('<fieldset disabled><input type="checkbox" name="news"></fieldset>', anyArgs()))
            .toEqual({title: 'Hi'});
        expect(await send('<input type="checkbox" name="t" value="1"><input type="checkbox" name="t" value="2">',
            anyArgs())).toEqual({title: 'Hi', t: []});
    });
});
