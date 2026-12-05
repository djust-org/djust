import { h, onMounted, onUnmounted, ref, useId } from 'vue';
import { useDjustWidget, vueWidget } from './vue-adapter.js';

const NotesEditor = {
    props: { label: String, revision: Number },
    setup(props) {
        const inputId = useId();
        const { emit } = useDjustWidget();
        const draft = ref('');
        const status = ref('');
        const saving = ref(false);

        function notify(phase) {
            document.dispatchEvent(new CustomEvent('widget-spike:lifecycle', {
                detail: { label: props.label, phase },
            }));
        }
        onMounted(() => notify('mounted'));
        onUnmounted(() => notify('destroyed'));

        async function save() {
            saving.value = true;
            try {
                const result = await emit('save', { text: draft.value });
                status.value = result.status === 'ok' ? 'Saved' : 'Save ' + result.status;
            } catch {
                status.value = 'Save failed';
            } finally {
                saving.value = false;
            }
        }

        return () => [
            h('p', ['Server revision ', h('strong', props.revision)]),
            h('label', { for: inputId }, props.label + ' draft'),
            h('textarea', {
                id: inputId, rows: 4, maxlength: 1000, value: draft.value,
                onInput: (event) => { draft.value = event.target.value; },
            }),
            h('button', {
                type: 'button', disabled: saving.value, onClick: save,
            }, 'Save ' + props.label),
            h('p', { role: 'status' }, status.value),
        ];
    },
};

// djust's native widget runtime (#4386) loads this bundle on demand from
// DJUST_WIDGETS and mounts each {% djust_widget %} that names it.
window.djust.widgets.register('spike-notes-vue', vueWidget(NotesEditor));
