<script>
    import { onDestroy, onMount } from 'svelte';
    import { useDjustWidget } from './svelte-adapter.js';

    let { label, revision } = $props();
    const inputId = $props.id();
    const { emit } = useDjustWidget();
    let draft = $state('');
    let status = $state('');
    let saving = $state(false);

    function notify(phase) {
        document.dispatchEvent(new CustomEvent('widget-spike:lifecycle', { detail: { label, phase } }));
    }

    onMount(() => notify('mounted'));
    onDestroy(() => notify('destroyed'));

    async function save() {
        saving = true;
        try {
            const result = await emit('save', { text: draft });
            status = result.status === 'ok' ? 'Saved' : 'Save ' + result.status;
        } catch {
            status = 'Save failed';
        } finally {
            saving = false;
        }
    }
</script>

<p>Server revision <strong>{revision}</strong></p>
<label for={inputId}>{label} draft</label>
<textarea id={inputId} rows="4" maxlength="1000" bind:value={draft}></textarea>
<button type="button" disabled={saving} onclick={save}>Save {label}</button>
<p role="status">{status}</p>
