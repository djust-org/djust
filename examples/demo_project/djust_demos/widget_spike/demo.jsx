import React, { useEffect, useId, useState } from 'react';
import { reactWidget, useDjustWidget } from './react-adapter.js';
import { createWidgetHook } from './widget-hook.js';

function NotesEditor({ label, revision }) {
    const inputId = useId();
    const { emit } = useDjustWidget();
    const [draft, setDraft] = useState('');
    const [status, setStatus] = useState('');
    const [saving, setSaving] = useState(false);

    useEffect(() => {
        const notify = (phase) => document.dispatchEvent(
            new CustomEvent('widget-spike:lifecycle', { detail: { label, phase } }),
        );
        notify('mounted');
        return () => notify('destroyed');
    }, [label]);

    async function save() {
        setSaving(true);
        try {
            const result = await emit('save', { text: draft });
            setStatus(result.status === 'ok' ? 'Saved' : 'Save ' + result.status);
        } catch {
            setStatus('Save failed');
        } finally {
            setSaving(false);
        }
    }

    return (
        <>
            <p>Server revision <strong>{revision}</strong></p>
            <label htmlFor={inputId}>{label} draft</label>
            <textarea id={inputId} rows={4} value={draft} maxLength={1000}
                      onChange={(event) => setDraft(event.target.value)} />
            <button type="button" disabled={saving} onClick={save}>Save {label}</button>
            <p role="status">{status}</p>
        </>
    );
}

window.DjustHooks ??= {};
window.DjustHooks.WidgetSpike = createWidgetHook(new Map([
    ['NotesEditor', reactWidget(NotesEditor)],
]));
