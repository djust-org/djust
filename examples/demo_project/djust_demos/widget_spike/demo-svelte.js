import NotesEditor from './NotesEditor.svelte';
import { svelteWidget } from './svelte-adapter.js';
import { createWidgetHook } from './widget-hook.js';

window.DjustHooks ??= {};
window.DjustHooks.WidgetSpike = createWidgetHook(new Map([
    ['NotesEditor', svelteWidget(NotesEditor)],
]));
