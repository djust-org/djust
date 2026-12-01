import assert from 'node:assert/strict';
import { test } from 'vitest';
import { createWidgetHook } from '../../examples/demo_project/djust_demos/widget_spike/widget-hook.js';

function plainAdapter() {
    const calls = [];
    const adapter = {
        mount(element, props, bridge) {
            calls.push(['mount', element, props, bridge]);
            return {
                update(nextProps) { calls.push(['update', nextProps]); },
                destroy() { calls.push(['destroy']); },
            };
        },
    };
    return { calls, adapter };
}

function hookFor(adapter) {
    const instance = Object.create(createWidgetHook(new Map([['plain', adapter]])));
    instance.values = { widget: 'plain', props: { n: 0 }, events: { save: 'save_widget' } };
    instance.el = { getAttribute: () => JSON.stringify(instance.values.props) };
    instance.element = {
        id: 'widget-mount',
        parentElement: instance.el,
        getAttribute: () => 'ignore',
    };
    instance.target = () => instance.element;
    instance.sent = [];
    instance.pushEvent = (...args) => {
        instance.sent.push(args);
        return Promise.resolve({ status: 'ok' });
    };
    return instance;
}

test('a plain adapter receives snapshots and remounts only when its element changes', () => {
    const { calls, adapter } = plainAdapter();
    const hook = hookFor(adapter);
    hook.mounted();
    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0].slice(0, 3), ['mount', hook.element, { n: 0 }]);
    hook.updated();
    assert.equal(calls.length, 1);
    hook.values.props = { n: 1 };
    hook.updated();
    assert.deepEqual(calls[1], ['update', { n: 1 }]);
    hook.element = { ...hook.element };
    hook.updated();
    hook.destroyed();
    hook.destroyed();
    assert.deepEqual(calls.map(([operation]) => operation),
        ['mount', 'update', 'destroy', 'mount', 'destroy']);
});

test('the bridge routes declared actions and drops events after teardown', async () => {
    const { calls, adapter } = plainAdapter();
    const hook = hookFor(adapter);
    hook.mounted();
    const { emit } = calls[0][3];
    assert.equal((await emit('missing', {})).status, 'rejected');
    assert.equal((await emit('constructor', {})).status, 'rejected');
    assert.equal((await emit('save', null)).status, 'rejected');
    assert.equal((await emit('save', { text: 'note' })).status, 'ok');
    hook.values.events = { save: 'save_new' };
    assert.equal((await emit('save')).status, 'ok');
    hook.destroyed();
    assert.equal((await emit('save', {})).status, 'cancelled');
    assert.deepEqual(hook.sent, [
        ['save_widget', { text: 'note' }, { outcome: true }],
        ['save_new', {}, { outcome: true }],
    ]);
});

test('the hook requires a direct child mount with ignored DOM and a stable ID', () => {
    const { calls, adapter } = plainAdapter();
    const hook = hookFor(adapter);
    hook.element.getAttribute = () => null;
    assert.throws(() => hook.mounted(), /Invalid component, props, or ignored mount/);
    assert.equal(calls.length, 0);
});
