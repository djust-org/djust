import { JSDOM } from 'jsdom';
import { readFileSync } from 'node:fs';
import { afterEach, expect, test, vi } from 'vitest';
import { readClientSource } from '../../scripts/client-source.mjs';

const source = readClientSource('python/djust/static/djust/src/55-widgets.ts');
let dom;
afterEach(() => dom?.window.close());

function setup(loader = vi.fn()) {
    dom = new JSDOM('<main><div id="notes"><div id="notes-mount" dj-update="ignore"></div></div></main>', {
        runScripts: 'outside-only',
    });
    const { window } = dom;
    const client = { hooks: {}, _loadWidgetAsset: loader };
    window.djust = client;
    window.eval(source);
    const el = window.document.getElementById('notes');
    const instance = Object.assign(Object.create(client.hooks.DjustWidget), {
        el,
        values: { widget: 'notes-editor', props: { revision: 0 }, events: { save: 'save_notes' } },
        target: () => el.firstElementChild,
        pushEvent: vi.fn(() => Promise.resolve({ status: 'ok' })),
    });
    instance.el.setAttribute('dj-hook-value-props', '{"revision":0}');
    return { client, instance };
}

test('a registered adapter receives updated props and emits only mapped actions', async () => {
    const { client, instance } = setup();
    const renderer = { update: vi.fn(), destroy: vi.fn() };
    const mount = vi.fn(() => renderer);
    client.widgets.register('notes-editor', { mount });
    instance.mounted();
    instance.updated();
    expect(mount).toHaveBeenCalledTimes(1);
    expect(renderer.update).not.toHaveBeenCalled();
    const { emit } = mount.mock.calls[0][2];
    expect(await emit('constructor')).toMatchObject({ status: 'rejected' });
    expect(await emit('save', { text: 'draft' })).toMatchObject({ status: 'ok' });
    expect(instance.pushEvent).toHaveBeenCalledExactlyOnceWith('save_notes', { text: 'draft' }, { outcome: true });
    instance.values.props = { revision: 1 };
    instance.el.setAttribute('dj-hook-value-props', '{"revision":1}');
    instance.updated();
    expect(renderer.update).toHaveBeenCalledExactlyOnceWith({ revision: 1 });
    instance.destroyed();
    instance.destroyed();
    expect(renderer.destroy).toHaveBeenCalledTimes(1);
    expect(await emit('save')).toMatchObject({ status: 'cancelled' });
});

test('an asset that completes after removal cannot mount a detached widget', async () => {
    let loaded;
    const loader = vi.fn(() => new Promise((resolve) => { loaded = resolve; }));
    const { client, instance } = setup(loader);
    instance.mounted();
    instance.updated();
    expect(loader).toHaveBeenCalledExactlyOnceWith('notes-editor');
    instance.el.remove();
    instance.destroyed();
    const mount = vi.fn();
    client.widgets.register('notes-editor', { mount });
    loaded();
    await Promise.resolve();
    await Promise.resolve();
    expect(mount).not.toHaveBeenCalled();
});

test('a failed asset leaves usable fallback text and does not retry on updates', async () => {
    const loader = vi.fn(() => Promise.reject(new Error('asset unavailable')));
    const { instance } = setup(loader);
    instance.mounted();
    await vi.waitFor(() => expect(instance.el.getAttribute('data-dj-widget-status')).toBe('error'));
    expect(instance.target().textContent).toEqual('This widget is unavailable.');
    instance.updated();
    expect(loader).toHaveBeenCalledTimes(1);
});
