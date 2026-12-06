import { mount, unmount } from "svelte";
import NotesEditor from "./NotesEditor.svelte";

window.djust.widgets.register("notes-editor", {
    mount(element, props, { emit }) {
        let instance = mount(NotesEditor, {
            target: element,
            props: { initialProps: props, emit },
        });

        return {
            update(props) {
                instance?.update(props);
            },
            destroy() {
                if (!instance) return;
                const mounted = instance;
                instance = null;
                return unmount(mounted);
            },
        };
    },
});
