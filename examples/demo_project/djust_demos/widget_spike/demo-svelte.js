import NotesEditor from './NotesEditor.svelte';
import { svelteWidget } from './svelte-adapter.js';

// djust's native widget runtime (#4386) loads this bundle on demand from
// DJUST_WIDGETS and mounts each {% djust_widget %} that names it.
window.djust.widgets.register('spike-notes-svelte', svelteWidget(NotesEditor));
