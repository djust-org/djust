<script>
    import { onDestroy, untrack } from "svelte";

    let { initialProps, emit } = $props();
    const inputId = $props.id();
    let presentation = $state.raw(untrack(() => initialProps));
    let draft = $state(untrack(() => initialProps.text ?? ""));
    let saving = $state(false);
    let status = $state("");
    let destroyed = false;

    export function update(props) {
        presentation = props;
    }

    onDestroy(() => {
        destroyed = true;
    });

    function saveMessage(outcome) {
        switch (outcome?.status) {
            case "ok": return "Saved";
            case "rejected": return "Save rejected";
            case "rate_limited": return "Saving too quickly. Try again.";
            case "cancelled": return "Save cancelled";
            case "disconnected": return "Save failed. Connection unavailable.";
            default: return "Save failed";
        }
    }

    async function save() {
        if (saving || destroyed) return;
        saving = true;
        status = "Saving…";
        let message;
        try {
            message = saveMessage(await emit("save", { text: draft }));
        } catch {
            message = "Save failed";
        }
        if (!destroyed) {
            status = message;
            saving = false;
        }
    }
</script>

{#if presentation.revision != null}
    <p>Server revision {presentation.revision}</p>
{/if}
<label for={inputId}>{presentation.label ?? "Notes"} draft</label>
<textarea id={inputId} rows="4" bind:value={draft}></textarea>
<button type="button" disabled={saving} onclick={save}>Save</button>
<p role="status">{status}</p>
