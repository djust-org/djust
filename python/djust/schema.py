"""
Schema extraction for the djust framework.

Provides machine-readable metadata about framework directives, lifecycle methods,
decorators, and project-specific LiveView introspection. Used by:
- ``python manage.py djust_schema`` — JSON schema output
- ``python manage.py djust_ai_context`` — AI-friendly project documentation
- MCP server for IDE integration
"""

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# ============================================================================
# Framework Schema — static metadata, no Django setup required
# ============================================================================

#: Complete registry of dj-* template directives
DIRECTIVES: List[Dict[str, Any]] = [
    # --- Event directives (send server events) ---
    {
        "name": "dj-click",
        "category": "event",
        "description": "Send event to server on click",
        "value": "handler_name or handler_name('arg1', arg2)",
        "dom_event": "click",
        "example": '<button dj-click="increment">+1</button>',
        "params_sent": ["data-* attributes", "positional args from handler syntax"],
        "modifiers": [],
    },
    {
        "name": "dj-submit",
        "category": "event",
        "description": "Send form data to server on submit. The client calls e.preventDefault() but does not clear the form: "
        "it resets the form the event came from (the submitted form, or the form holding the element "
        "that sent the event; with neither, the view's only form, never one of several) only when the "
        "server's answer carries reset_form, an answer that changes nothing in the DOM included. FormMixin.reset_form() sets it "
        "(never automatically after a valid submit), and any @event_handler can request it with "
        "self.reset_submitted_form(), which sets the _should_reset_form flag.",
        "value": "handler_name",
        "dom_event": "submit",
        "example": '<form dj-submit="create_item"><input name="title"><button>Add</button></form>',
        "params_sent": ["all form field name/value pairs"],
        "modifiers": [],
    },
    {
        "name": "dj-change",
        "category": "event",
        "description": "Send event on input change (fires on blur for text, immediately for checkboxes/selects)",
        "value": "handler_name",
        "dom_event": "change",
        "example": '<select dj-change="filter_by"><option>All</option></select>',
        "params_sent": ["value", "field"],
        "modifiers": [],
    },
    {
        "name": "dj-input",
        "category": "event",
        "description": "Send event on the input event. Text-like fields (text, search, email, url, tel, "
        "password, textarea) are debounced 300ms by default, so a burst of typing sends one event; "
        "range and color are throttled 150ms, number 100ms; checkbox, radio and select send "
        "immediately. Any other input type (date, time, datetime-local, month, week, file, "
        "custom elements) falls back to a 300ms debounce. "
        'dj-debounce / dj-throttle override the default, and dj-debounce="0" '
        "sends an event for every keystroke.",
        "value": "handler_name",
        "dom_event": "input",
        "example": '<input dj-input="search" name="query">',
        "params_sent": ["value", "field"],
        "modifiers": [],
        "related_attributes": ["data-debounce", "data-throttle", "dj-debounce", "dj-throttle"],
    },
    {
        "name": "dj-blur",
        "category": "event",
        "description": "Send event when element loses focus",
        "value": "handler_name",
        "dom_event": "blur",
        "example": '<input dj-blur="validate_field" name="email">',
        "params_sent": ["value", "field"],
        "modifiers": [],
    },
    {
        "name": "dj-focus",
        "category": "event",
        "description": "Send event when element receives focus",
        "value": "handler_name",
        "dom_event": "focus",
        "example": '<input dj-focus="track_focus" name="search">',
        "params_sent": ["value", "field"],
        "modifiers": [],
    },
    {
        "name": "dj-keydown",
        "category": "event",
        "description": "Send event on keydown. Supports key modifiers (e.g., dj-keydown.enter).",
        "value": "handler_name or handler_name.enter",
        "dom_event": "keydown",
        "example": '<input dj-keydown.enter="submit_search">',
        "params_sent": ["key", "code", "value", "field"],
        "modifiers": ["enter", "escape", "space"],
    },
    {
        "name": "dj-keyup",
        "category": "event",
        "description": "Send event on keyup. Supports key modifiers like dj-keydown.",
        "value": "handler_name or handler_name.escape",
        "dom_event": "keyup",
        "example": '<input dj-keyup.escape="clear_search">',
        "params_sent": ["key", "code", "value", "field"],
        "modifiers": ["enter", "escape", "space"],
    },
    {
        "name": "dj-mouseenter",
        "category": "event",
        "description": "Send event when the pointer enters the element. Non-bubbling: entering a child fires neither the parent's dj-mouseleave nor a second dj-mouseenter.",
        "value": "handler_name",
        "dom_event": "mouseenter",
        "example": '<div dj-mouseenter="preview">Hover me</div>',
        "params_sent": ["data-* attributes", "positional args from handler syntax"],
        "modifiers": [],
    },
    {
        "name": "dj-mouseleave",
        "category": "event",
        "description": "Send event when the pointer leaves the element. Non-bubbling: moving into a child element does not fire it.",
        "value": "handler_name",
        "dom_event": "mouseleave",
        "example": '<div dj-mouseenter="preview" dj-mouseleave="hide_preview">Hover me</div>',
        "params_sent": ["data-* attributes", "positional args from handler syntax"],
        "modifiers": [],
    },
    {
        "name": "dj-poll",
        "category": "event",
        "description": "Declarative polling: periodically send event to server. Pauses when tab is hidden.",
        "value": "handler_name",
        "dom_event": "timer (setInterval)",
        "example": '<div dj-poll="refresh_data" dj-poll-interval="5000">...</div>',
        "params_sent": ["data-* attributes"],
        "modifiers": [],
        "related_attributes": ["dj-poll-interval"],
    },
    # --- Two-way binding ---
    {
        "name": "dj-model",
        "category": "binding",
        "description": "Two-way data binding between form element and server state. "
        "Syncs on 'input' event by default.",
        "value": "field_name",
        "dom_event": "input",
        "example": '<input type="text" dj-model="search_query">',
        "params_sent": ["field", "value"],
        "modifiers": ["lazy", "debounce-N"],
        "modifier_details": {
            "lazy": "Sync on 'change' event (blur) instead of every keystroke",
            "debounce-N": "Debounce by N milliseconds (e.g., dj-model.debounce-500)",
        },
    },
    # --- DOM update control ---
    {
        "name": "dj-update",
        "category": "dom",
        "description": "Control how server HTML updates are applied to this element",
        "value": "append | prepend | replace | ignore",
        "example": '<ul dj-update="append" id="messages">{% for msg in messages %}<li>{{ msg }}</li>{% endfor %}</ul>',
        "note": "Element MUST have an id attribute. Use with temporary_assigns for memory-efficient lists.",
    },
    {
        "name": "dj-target",
        "category": "dom",
        "description": "INERT — the selector is read on dj-click, dj-change and key events but "
        "dropped before the event is sent, so it does not scope or change the server re-render.",
        "value": "CSS selector (e.g., #sidebar, .panel)",
        "example": "<!-- INERT: dj-target is dropped before the event is sent --> "
        '<button dj-click="refresh_sidebar" dj-target="#sidebar">Refresh</button>',
    },
    # --- Loading states ---
    {
        "name": "dj-loading.disable",
        "category": "loading",
        "description": "Disable element while event is in flight",
        "value": "(no value needed)",
        "example": '<button dj-click="save" dj-loading.disable>Save</button>',
    },
    {
        "name": "dj-loading.class",
        "category": "loading",
        "description": "Add CSS class while event is in flight",
        "value": "class_name",
        "example": '<button dj-click="save" dj-loading.class="opacity-50">Save</button>',
    },
    {
        "name": "dj-loading.show",
        "category": "loading",
        "description": "Show element (set display) while event is in flight",
        "value": "display_value (default: 'block')",
        "example": '<div dj-loading.show="flex" style="display:none">Loading...</div>',
    },
    {
        "name": "dj-loading.hide",
        "category": "loading",
        "description": "Hide element while event is in flight",
        "value": "(no value needed)",
        "example": "<div dj-loading.hide>Normal content</div>",
    },
    {
        "name": "dj-loading",
        "category": "loading",
        "description": "Shorthand for dj-loading.for plus dj-loading.show: the element is hidden "
        "when it registers and shown (its own inline display, else block) while the named "
        "event is in flight. It does not disable anything.",
        "value": "event_name",
        "example": '<span dj-loading="save">Saving...</span>',
    },
    {
        "name": "dj-loading.for",
        "category": "loading",
        "description": "Names the event whose in-flight state this element follows, so the "
        "element can sit away from the trigger (within the same LiveView or component). It "
        "only picks the event: combine it with dj-loading.show, .hide, .disable or .class; "
        "on its own it does nothing.",
        "value": "event_name",
        "example": '<span dj-loading.for="save" dj-loading.show style="display:none">Saving...</span>',
    },
    # --- Client-side actions (no server round-trip) ---
    {
        "name": "dj-copy",
        "category": "client",
        "description": "Copy attribute value to clipboard on click (client-only, no server event)",
        "value": "text to copy (can use template variables)",
        "example": '<button dj-copy="{{ api_key }}">Copy Key</button>',
        "related_attributes": ["dj-copy-class", "dj-copy-event", "dj-copy-feedback"],
        "related_attribute_details": {
            "dj-copy-class": "CSS class applied to the button while showing feedback (default: 'dj-copied')",
            "dj-copy-event": "Server event name to also fire after a successful copy",
            "dj-copy-feedback": "Temporary button text shown after copying (default: 'Copied!')",
        },
    },
    {
        "name": "dj-confirm",
        "category": "modifier",
        "description": "Show browser confirm() dialog before sending event. Cancels if user declines.",
        "value": "confirmation message",
        "example": '<button dj-click="delete_item" dj-confirm="Are you sure?">Delete</button>',
    },
    # --- Hooks (client JS lifecycle) ---
    {
        "name": "dj-hook",
        "category": "hooks",
        "description": "Attach a client-side JS hook to this element. Hook receives mounted/updated/destroyed callbacks.",
        "value": "HookName (registered in window.djust.hooks)",
        "example": '<canvas dj-hook="MyChart" data-values="{{ chart_data }}"></canvas>',
        "hook_callbacks": [
            "mounted",
            "updated",
            "destroyed",
            "disconnected",
            "reconnected",
            "beforeUpdate",
        ],
        "hook_api": [
            "this.el",
            "this.viewName",
            "this.pushEvent(event, payload)",
            "this.handleEvent(event, callback)",
            "this.values.<camelCase> (reads dj-hook-value-<kebab-case>, ADR-025)",
            "this.target(name) / this.targets(name) (scoped query via dj-hook-target)",
        ],
        "related_attributes": ["dj-hook-value-*", "dj-hook-target"],
        "related_attribute_details": {
            "dj-hook-value-*": "Typed value exposed to the hook as this.values.<camelCase> "
            "(ADR-025). e.g. dj-hook-value-code='\"007\"' -> this.values.code. Kebab-case "
            "attribute suffix maps to camelCase property; read-only from JS.",
            "dj-hook-target": "Marks a descendant of the hook's element as a named scoped "
            "query target, retrieved via this.target(name) / this.targets(name).",
        },
    },
    # --- Navigation ---
    {
        "name": "dj-patch",
        "category": "navigation",
        "description": "Update URL params without remounting the view (client-side pushState + server url_change)",
        "value": "URL path or query string",
        "example": '<a dj-patch="?page=2&sort=name">Page 2</a>',
    },
    {
        "name": "dj-navigate",
        "category": "navigation",
        "description": "Navigate to a different LiveView over the existing WebSocket (no page reload)",
        "value": "URL path",
        "example": '<a dj-navigate="/items/42/">View Item</a>',
    },
    # --- Streaming ---
    {
        "name": "dj-stream",
        "category": "streaming",
        "description": "Mark element as a stream target for server-pushed DOM operations",
        "value": "stream_name",
        "example": '<ul dj-stream="messages">{% for msg in streams.messages %}<li>{{ msg }}</li>{% endfor %}</ul>',
    },
    {
        "name": "dj-stream-mode",
        "category": "streaming",
        "description": "Default insertion mode for streaming text content",
        "value": "append | replace | prepend",
        "example": '<div dj-stream="output" dj-stream-mode="append"></div>',
    },
    # --- File uploads ---
    {
        "name": "dj-upload",
        "category": "upload",
        "description": "Bind a file input to an upload slot (binary WebSocket upload)",
        "value": "upload_slot_name",
        "example": '<input type="file" dj-upload="avatar">',
    },
    {
        "name": "dj-upload-drop",
        "category": "upload",
        "description": "Mark element as a drag-and-drop zone for file uploads",
        "value": "upload_slot_name",
        "example": '<div dj-upload-drop="attachments">Drop files here</div>',
    },
    {
        "name": "dj-upload-preview",
        "category": "upload",
        "description": "Container for image upload previews (auto-populated with thumbnails)",
        "value": "upload_slot_name",
        "example": '<div dj-upload-preview="avatar"></div>',
    },
    {
        "name": "dj-upload-progress",
        "category": "upload",
        "description": (
            "Progress for the slot's running upload. An empty container gets a "
            "<progress> item per file; a container (or <progress>) that already "
            "holds a bar, such as theme_progress output, has that bar driven by "
            "the upload."
        ),
        "value": "upload_slot_name",
        "example": '<div dj-upload-progress="attachments"></div>',
    },
    # --- Supplementary attributes (used alongside event directives) ---
    {
        "name": "dj-poll-interval",
        "category": "modifier",
        "description": "Polling interval in milliseconds for dj-poll (default: 5000)",
        "value": "milliseconds",
        "example": '<div dj-poll="refresh" dj-poll-interval="3000">...</div>',
    },
    {
        "name": "dj-debounce",
        "category": "modifier",
        "description": "Debounce a rate-limited event directive (dj-input/dj-change/dj-keydown/"
        "dj-keyup) by N milliseconds, or 'blur' to defer until the field loses focus. "
        "Takes precedence over the legacy data-debounce attribute.",
        "value": "milliseconds | 'blur'",
        "example": '<input dj-input="search" dj-debounce="500">',
    },
    {
        "name": "dj-throttle",
        "category": "modifier",
        "description": "Throttle a rate-limited event directive to at most once per N "
        "milliseconds. Takes precedence over the legacy data-throttle attribute.",
        "value": "milliseconds",
        "example": '<input dj-input="live_search" dj-throttle="200">',
    },
    {
        "name": "dj-mounted",
        "category": "event",
        "description": "Fire a server event the first time this element enters the DOM "
        "after initial page mount (e.g. an element revealed by a later {% if %} patch "
        "or a modal that opens later). Fires once per DOM node.",
        "value": "handler_name",
        "example": '<div dj-mounted="chart_ready" dj-value-chart-id="{{ id }}">...</div>',
    },
    {
        "name": "dj-click-away",
        "category": "event",
        "description": "Fire a server event when a click occurs outside this element "
        "(commonly used to close dropdowns/popovers).",
        "value": "handler_name",
        "example": '<div dj-click-away="close_menu">...</div>',
    },
    {
        "name": "dj-shortcut",
        "category": "event",
        "description": "Bind one or more keyboard shortcuts to server events. Comma-separated "
        "bindings of the form '[modifier+...]key:handler[:prevent]'. Ignored while a form "
        "input has focus unless dj-shortcut-in-input is also present.",
        "value": "'ctrl+k:open_search,escape:close_modal:prevent'",
        "example": '<body dj-shortcut="ctrl+k:open_search,escape:close_modal:prevent">',
        "related_attributes": ["dj-shortcut-in-input"],
        "related_attribute_details": {
            "dj-shortcut-in-input": "Opt-in flag: also fire the shortcut while a form field has focus.",
        },
    },
    {
        "name": "dj-paste",
        "category": "event",
        "description": "Fire a server event on paste, with structured payload (text, html, "
        "and file metadata from the clipboard). Pasted files flow through the dj-upload "
        "pipeline rather than the WebSocket event frame.",
        "value": "handler_name",
        "example": '<div dj-paste="handle_paste" contenteditable>...</div>',
        "related_attributes": ["dj-paste-suppress"],
        "related_attribute_details": {
            "dj-paste-suppress": "Prevent the browser's default paste behavior after dispatch.",
        },
    },
    {
        "name": "dj-mutation",
        "category": "event",
        "description": "Fire a server event when this element's attributes or children "
        "change (bridges third-party widgets — charts, maps, rich-text editors — that "
        "mutate the DOM outside djust's control). Observes attribute changes if "
        "dj-mutation-attr is set, otherwise observes childList changes.",
        "value": "handler_name",
        "example": '<div dj-mutation="on_change" dj-mutation-attr="class,style">...</div>',
        "related_attributes": ["dj-mutation-attr", "dj-mutation-debounce"],
        "related_attribute_details": {
            "dj-mutation-attr": "Comma-separated attribute names to observe (default: observe childList instead).",
            "dj-mutation-debounce": "Coalesce bursts of mutations within N ms into one server event (default: 150).",
        },
    },
    {
        "name": "dj-lazy",
        "category": "performance",
        "description": "Defer WebSocket connection and LiveView mounting until the element "
        "enters the viewport, is clicked, or is hovered — reduces memory/connections for "
        "below-fold LiveViews.",
        "value": "'viewport' (default) | 'click' | 'hover'",
        "example": '<div dj-view="my_view" dj-lazy>...</div>',
    },
    {
        "name": "dj-prefetch",
        "category": "performance",
        "description": "Prefetch a same-origin link's page after a 65 ms hover (immediately on "
        'touchstart) by adding <link rel="prefetch">, or a low-priority fetch where that is '
        "unsupported. Skipped when Save-Data is on. Value 'false' opts a link out of both "
        "prefetch layers: this intent prefetch and the older service-worker hover prefetch "
        "(which otherwise warms any same-origin link under an active service worker; "
        "data-no-prefetch also opts out of that one).",
        "value": "(no value needed) | 'false'",
        "example": '<a href="/reports/" dj-prefetch>View reports</a>',
    },
    {
        "name": "dj-track-static",
        "category": "performance",
        "description": "Detect stale static assets (script/link) after a WebSocket "
        "reconnect and dispatch a djust:stale-assets event, or reload the page automatically "
        "when the value is 'reload'.",
        "value": "(no value needed) | 'reload'",
        "example": "<script dj-track-static src=\"{% static 'js/app.abc123.js' %}\"></script>",
    },
    {
        "name": "dj-viewport-top",
        "category": "streaming",
        "description": "Fire a server event once when the first child of this container "
        "enters the viewport (bidirectional infinite scroll, backward pagination).",
        "value": "handler_name",
        "example": '<div dj-stream="messages" dj-viewport-top="load_older">...</div>',
        "related_attributes": ["dj-viewport-threshold"],
        "related_attribute_details": {
            "dj-viewport-threshold": "IntersectionObserver threshold, 0-1 (default: 0.1).",
        },
    },
    {
        "name": "dj-viewport-bottom",
        "category": "streaming",
        "description": "Fire a server event once when the last child of this container "
        "enters the viewport (bidirectional infinite scroll, forward pagination).",
        "value": "handler_name",
        "example": '<div dj-stream="messages" dj-viewport-bottom="load_newer">...</div>',
        "related_attributes": ["dj-viewport-threshold"],
        "related_attribute_details": {
            "dj-viewport-threshold": "IntersectionObserver threshold, 0-1 (default: 0.1).",
        },
    },
    {
        "name": "dj-virtual",
        "category": "performance",
        "description": "Render only the visible slice of a large list (windowed/virtual "
        "list with DOM recycling). Value names the context list variable driving the list.",
        "value": "items_var_name",
        "example": '<div dj-virtual="items" dj-virtual-item-height="48">...</div>',
        "related_attributes": [
            "dj-virtual-item-height",
            "dj-virtual-variable-height",
            "dj-virtual-overscan",
            "dj-virtual-estimated-height",
            "dj-virtual-key-attr",
        ],
        "related_attribute_details": {
            "dj-virtual-item-height": "Fixed pixel height per item.",
            "dj-virtual-variable-height": "Opt into variable heights, measured via ResizeObserver.",
            "dj-virtual-overscan": "Rows rendered above/below the viewport (default: 3).",
            "dj-virtual-estimated-height": "Baseline height for unmeasured items in variable mode (default: 50).",
            "dj-virtual-key-attr": "Attribute used as the height-cache key in variable mode (default: 'data-key').",
        },
    },
    {
        "name": "dj-key",
        "category": "performance",
        "description": (
            "Stable identity for an item in a list, so the VDOM differ can MOVE a "
            "row when the list reorders. Without it the differ falls back to "
            "positional diffing: rows are paired by position and each existing row "
            "is rewritten in place, so focus, input values, scroll position and any "
            "client-side state attached to a row stay with the position instead of "
            "following the item. Read by the Rust template "
            "parser into VNode.key (crates/djust_vdom/src/parser.rs), where "
            "`data-key` is accepted as an equivalent spelling. Keys must be "
            "UNIQUE among siblings: a duplicate is ambiguous, so the differ "
            "demotes those siblings to positional diffing and warns DJE-051. "
            "Prefer this over an authored dj-id, which the parser ignores "
            "(#1253)."
        ),
        "value": "unique_value_per_item",
        "example": '{% for item in items %}<li dj-key="{{ item.id }}">{{ item.name }}</li>{% endfor %}',
        "related_attributes": ["data-key"],
        "related_attribute_details": {
            "data-key": (
                "Equivalent spelling, accepted by the same parser branch. Also "
                "the default height-cache key for dj-virtual in variable-height "
                "mode (see dj-virtual-key-attr)."
            ),
        },
    },
    {
        "name": "dj-transition",
        "category": "animation",
        "description": "Declarative CSS enter transition. Three-token form 'start active "
        "end' applies each class in a phase; single-token short form applies one class "
        "and waits for transitionend.",
        "value": "'start active end' | 'class-name'",
        "example": '<div dj-transition="opacity-0 transition-opacity-300 opacity-100">Fades in</div>',
    },
    {
        "name": "dj-remove",
        "category": "animation",
        "description": "Declarative CSS exit transition. When a VDOM patch would remove "
        "this element, djust delays the removal until the transition completes (or a "
        "fallback timeout fires).",
        "value": "'start active end' | 'class-name'",
        "example": '<li dj-remove="fade-out">Toast</li>',
        "related_attributes": ["dj-remove-duration"],
        "related_attribute_details": {
            "dj-remove-duration": "Override the fallback timeout in ms (default: 600, clamped 0-30000).",
        },
    },
    {
        "name": "dj-transition-group",
        "category": "animation",
        "description": "Orchestrate enter/leave animations for a list of children by "
        "wiring dj-transition/dj-remove specs onto each child automatically.",
        "value": "(no value, use dj-group-enter/dj-group-leave) | 'enter-spec | leave-spec'",
        "example": (
            '<ul dj-transition-group dj-group-enter="opacity-0 transition-opacity-300 opacity-100" '
            'dj-group-leave="opacity-100 transition-opacity-300 opacity-0">...</ul>'
        ),
        "related_attributes": ["dj-group-enter", "dj-group-leave", "dj-group-appear"],
        "related_attribute_details": {
            "dj-group-enter": "Enter transition spec applied to newly-added children.",
            "dj-group-leave": "Leave transition spec applied to removed children.",
            "dj-group-appear": "Also animate children present on first render (not just later additions).",
        },
    },
    {
        "name": "dj-view-transitions",
        "category": "animation",
        "description": "Opt in to wrapping VDOM patches in the browser's "
        "document.startViewTransition() API (cross-fade by default; "
        "view-transition-name enables shared-element morphs). Placed on "
        "<body>. No-ops gracefully when unsupported (Firefox) or when the "
        "user has requested prefers-reduced-motion: reduce.",
        "value": "(no value needed)",
        "example": "<body dj-view-transitions>",
    },
    {
        "name": "dj-flip",
        "category": "animation",
        "description": "FLIP-technique reorder animation: when a child of this element "
        "reorders, animate it from its old screen position to its new one.",
        "value": "(no value needed)",
        "example": '<ul dj-flip>{% for item in items %}<li id="item-{{ item.id }}">{{ item.label }}</li>{% endfor %}</ul>',
        "related_attributes": ["dj-flip-duration", "dj-flip-easing"],
        "related_attribute_details": {
            "dj-flip-duration": "Transition duration in ms (default: 300).",
            "dj-flip-easing": "CSS easing function for the transform transition.",
        },
    },
    {
        "name": "dj-dialog",
        "category": "dom",
        "description": "Native <dialog> modal integration. Toggling the value between "
        "'close'/'open' calls showModal()/close() on the element.",
        "value": "'open' | 'close'",
        "example": '<dialog id="settings" dj-dialog="{{ show_settings|yesno:\'open,close\' }}">...</dialog>',
        "related_attributes": ["dj-dialog-close-event", "dj-dialog-no-close"],
        "related_attribute_details": {
            "dj-dialog-close-event": "Server event fired when the user closes the dialog client-side "
            "(Escape, backdrop click), keeping server state in sync.",
            "dj-dialog-no-close": "Written by {% modal native=True %} when the close control is off; "
            "the client then keeps the dialog open on Escape and backdrop click. Not meant to be "
            "written by hand.",
        },
    },
    {
        "name": "dj-sticky-scroll",
        "category": "dom",
        "description": "Keep a scrollable container pinned to the bottom as new content "
        "is appended, backing off (and re-arming) based on user scroll position.",
        "value": "(no value needed)",
        "example": '<div dj-sticky-scroll style="overflow-y: auto; height: 400px">...</div>',
    },
    {
        "name": "dj-scroll-into-view",
        "category": "dom",
        "description": "Automatically scroll this element into view after a DOM update.",
        "value": "(no value needed) | scrollIntoView options string",
        "example": '<div id="latest-message" dj-scroll-into-view></div>',
    },
    {
        "name": "dj-ignore-attrs",
        "category": "dom",
        "description": "Mark HTML attributes as client-owned so VDOM SetAttr patches skip "
        "them — for browser-native elements (<dialog open>, <details open>) and "
        "third-party JS that manages attributes the server doesn't know about.",
        "value": "comma-separated attribute names",
        "example": '<dialog dj-ignore-attrs="open">...</dialog>',
    },
    {
        "name": "dj-cloak",
        "category": "dom",
        "description": "Hide this element (display:none via injected CSS) until the "
        "LiveView mount completes — prevents a flash of unstyled/un-hydrated content. "
        "Removed automatically once mounted.",
        "value": "(no value needed)",
        "example": "<div dj-cloak>Loading skeleton...</div>",
    },
    {
        "name": "dj-force-value",
        "category": "binding",
        "description": "Opt a focused form field into server-authoritative value sync "
        "during VDOM patches (by default, focused fields are skipped to preserve what "
        "the user is typing).",
        "value": "(no value needed)",
        "example": '<input dj-model="draft" dj-force-value>',
    },
    {
        "name": "dj-disable-with",
        "category": "loading",
        "description": "Disable the element and swap its text while its triggering event "
        "is in flight; original text is restored on response.",
        "value": "loading text",
        "example": '<button dj-click="save" dj-disable-with="Saving...">Save</button>',
    },
    {
        "name": "dj-lock",
        "category": "loading",
        "description": "Prevent duplicate submissions: locks the element (disables form "
        "fields, adds a CSS class otherwise) on first trigger and skips subsequent "
        "triggers until the response unlocks it.",
        "value": "(no value needed)",
        "example": '<button dj-click="submit_order" dj-lock>Place Order</button>',
    },
    {
        "name": "dj-form-pending",
        "category": "loading",
        "description": "React to an ancestor form's dj-submit being in-flight, without "
        "writing a hook. React 19 useFormStatus equivalent.",
        "value": "'hide' | 'show' | 'disabled'",
        "example": '<form dj-submit="save"><span dj-form-pending="show">Saving...</span></form>',
    },
    {
        "name": "dj-auto-recover",
        "category": "recovery",
        "description": "After a WebSocket or SSE reconnect, serialize this container's "
        "form field values and data-* attributes and fire the named event so the server "
        "can restore client-only state that didn't round-trip through the view. A strict "
        "handler declares form_values: dict[str, Any] and/or data_attrs: dict[str, str].",
        "value": "handler_name",
        "example": '<div dj-auto-recover="restore_draft">...</div>',
        "related_attributes": ["dj-no-recover"],
        "related_attribute_details": {
            "dj-no-recover": "Exclude an individual field within (or outside) an "
            "auto-recover container from recovery serialization.",
        },
    },
    {
        "name": "dj-no-submit",
        "category": "modifier",
        "description": "Swallow Enter-key submits from text inputs in this form (the "
        "'enter' mode); prevents accidental submission on multi-field forms.",
        "value": "'enter'",
        "example": '<form dj-submit="save" dj-no-submit="enter">...</form>',
    },
    {
        "name": "dj-offline-queue",
        "category": "recovery",
        "description": "Mark a LiveView root or control as participating in the "
        "IndexedDB offline mutation queue (OfflineQueueMixin). While offline, "
        "@offline_safe mutations are persisted locally and replayed FIFO on reconnect "
        "with version conflict checks and optimistic rollback.",
        "value": "(no value needed)",
        "example": "<div dj-root dj-offline-queue>...</div>",
    },
    {
        "name": "dj-trigger-action",
        "category": "modifier",
        "description": "Native POST bridge: marks a form the server may submit natively (full "
        "page navigation, not over the WebSocket) by calling self.trigger_submit('#form-id') "
        "in a handler; a form without this attribute is refused. For flows that need a real "
        "HTTP redirect (e.g. payment providers).",
        "value": "(no value needed)",
        "example": '<form id="checkout-form" action="/checkout/" method="post" dj-trigger-action>...</form>',
    },
    {
        "name": "dj-patch-reload",
        "category": "navigation",
        "description": "Opt-in escape hatch: force a full page navigation for this dj-patch "
        "element instead of an in-place client-side URL update. dj-navigate ignores it.",
        "value": "(no value needed)",
        "example": '<a dj-patch="?page=2" dj-patch-reload>Page 2</a>',
    },
    {
        "name": "dj-value-*",
        "category": "modifier",
        "description": "Pass static context alongside any event directive as typed "
        "params (Phoenix LiveView's phx-value-* equivalent). Supports the same "
        "':type' coercion suffixes as data-* attributes.",
        "value": "any string (kebab-case suffix -> snake_case param key)",
        "example": '<button dj-click="delete" dj-value-item-id:int="{{ item.id }}">Delete</button>',
    },
    {
        "name": "dj-window-*",
        "category": "event",
        "description": "Bind a keydown/keyup/click/scroll/resize listener scoped to "
        "`window` instead of the element — for global shortcuts and viewport-level "
        "events. Supports an optional '.key' modifier suffix for key events.",
        "value": "handler_name",
        "example": '<div dj-window-keydown.escape="close_modal">...</div>',
    },
    {
        "name": "dj-document-*",
        "category": "event",
        "description": "Bind a keydown/keyup/click listener scoped to `document` instead of the "
        "element. Supports an optional '.key' modifier suffix for key events. "
        "dj-document-scroll and dj-document-resize are parsed but never fire; use "
        "dj-window-scroll / dj-window-resize.",
        "value": "handler_name",
        "example": '<div dj-document-click="track_page_click">...</div>',
    },
]

#: Data attribute type coercion suffixes for passing typed params
DATA_ATTRIBUTE_TYPES = {
    "int": 'Parse as integer (data-count:int="42" -> 42)',
    "float": 'Parse as float (data-price:float="19.99" -> 19.99)',
    "bool": 'Parse as boolean (data-enabled:bool="true" -> True)',
    "json": 'Parse as JSON (data-tags:json=\'["a","b"]\' -> ["a","b"])',
    "list": 'Split by comma (data-items:list="a,b,c" -> ["a","b","c"])',
}

#: LiveView lifecycle methods
LIFECYCLE_METHODS: List[Dict[str, Any]] = [
    {
        "name": "mount",
        "signature": "def mount(self, request, **kwargs):",
        "description": "Called once when the view is first loaded (HTTP GET) and when "
        "WebSocket connects. Initialize state here.",
        "phase": "initialization",
        "required": False,
    },
    {
        "name": "connected",
        "signature": "def connected(self):",
        "description": "Called once per live (WebSocket or SSE) mount, after mount() or a "
        "state restore and handle_params() and before the first render. Never called on "
        "the HTTP render or the HTTP POST fallback. Raising fails the mount.",
        "phase": "initialization",
        "required": False,
    },
    {
        "name": "get_context_data",
        "signature": "def get_context_data(self, **kwargs) -> dict:",
        "description": "Return dict of template context variables. The template gets the "
        "view's declared state() fields, what this returns (which wins over a declared field "
        "of the same name) and what framework mixins provide: any other attribute set on self "
        "is not included by itself. Call super() and add each other name the template reads.",
        "phase": "rendering",
        "required": False,
    },
    {
        "name": "handle_params",
        "signature": "def handle_params(self, params: dict, uri: str):",
        "description": "Called when URL params change (via live_patch or browser back/forward). "
        "Override to update state from URL.",
        "phase": "navigation",
        "required": False,
    },
    {
        "name": "handle_invalid_params",
        "signature": "def handle_invalid_params(self, form, uri: str):",
        "description": "Called instead of handle_params() when the view's params_form rejects "
        "the URL. The default hands handle_params() the form's initial values; the messages "
        "are in the template as params_errors. Override to raise Http404 or answer 400.",
        "phase": "navigation",
        "required": False,
    },
    {
        "name": "handle_tick",
        "signature": "def handle_tick(self):",
        "description": "Called periodically every tick_every seconds, when that is set. "
        "Use for polling or periodic updates.",
        "phase": "lifecycle",
        "required": False,
    },
    {
        "name": "handle_live_change",
        "signature": "def handle_live_change(self, tables):",
        "description": "Called before a live_queries view renders because a table it reads was "
        "written. Reload rows the view copied; QuerySets are read again without it.",
        "phase": "lifecycle",
        "required": False,
    },
    {
        "name": "disconnected",
        "signature": "def disconnected(self):",
        "description": "Called once for each view that got connected(), when its live mount "
        "ends: the socket or SSE stream closed, or the view was replaced (live_redirect, a "
        "second mount), unmounted or revoked. Runs on a worker thread; the socket is gone, so "
        "nothing it queues is sent. Best effort: not called if the process dies. Exceptions "
        "are logged.",
        "phase": "lifecycle",
        "required": False,
    },
]
# No ``unmount`` entry: djust never calls a LiveView method by that name.
# ``connected`` and ``disconnected`` are the server-side hooks of #3007 (the
# callbacks of the same names on a ``dj-hook`` object are the client-side
# ones). The contract is in the LiveView API reference, "Lifecycle contract".

#: Class-level configuration attributes
CLASS_ATTRIBUTES: List[Dict[str, Any]] = [
    {
        "name": "template_name",
        "type": "Optional[str]",
        "description": "Path to Django template file",
        "example": "template_name = 'myapp/counter.html'",
    },
    {
        "name": "template",
        "type": "Optional[str]",
        "description": "Inline template string (alternative to template_name)",
        "example": 'template = "<div>{{ count }}</div>"',
    },
    {
        "name": "tick_every",
        "type": "Optional[float]",
        "description": "Seconds between two handle_tick() calls (e.g., 2)",
    },
    {
        "name": "live_queries",
        "type": "Union[bool, list]",
        "description": "Render again when a table the view reads is written by any code in the "
        "project: True, or the models to watch. Needs DJUST_CONFIG['live_queries'] = True in settings.",
        "example": "live_queries = True",
    },
    {
        "name": "live_queries_interval",
        "type": "float",
        "description": "Least seconds between two live-query refreshes of one page (default 0.5)",
    },
    {
        "name": "shared_render",
        "type": "bool",
        "description": "True when the page is the same for every viewer: a push or live-query "
        "refresh renders it once per process and every viewer gets that render.",
    },
    {
        "name": "temporary_assigns",
        "type": "Dict[str, Any]",
        "default": "{}",
        "description": "Assigns to clear from server memory after each render. "
        "Values are the reset defaults. Use with dj-update='append' in template.",
        "example": "temporary_assigns = {'messages': [], 'feed_items': []}",
    },
    {
        "name": "login_required",
        "type": "Optional[bool]",
        "description": "Require authenticated user. Set to True to protect, False to acknowledge public.",
    },
    {
        "name": "params_form",
        "type": "Optional[Type[forms.Form]]",
        "description": "Django form that declares the URL's query parameters. djust binds and "
        "cleans them before handle_params() on the HTTP GET, the socket/SSE mount, url_change "
        "and the HTTP fallback POST; invalid input goes to handle_invalid_params()",
        "example": "params_form = ListParams",
    },
    {
        "name": "params_form_fallback",
        "type": "str",
        "default": "'initial'",
        "description": "What the default handle_invalid_params() hands handle_params() when "
        "params_form rejects the URL: 'initial' (the initial value of every field) or 'fields' "
        "(keep the fields that validated, replace only the invalid ones with their initial value)",
        "example": "params_form_fallback = 'fields'",
    },
    {
        "name": "sw_cacheable",
        "type": "bool",
        "default": "False",
        "description": "Let the opt-in service worker cache this page's HTML (VDOM and shell "
        "caches); only for a page that renders the same HTML for everyone (#4176)",
        "example": "sw_cacheable = True",
    },
    {
        "name": "http_status_of_state",
        "type": "Mapping[str, int]",
        "default": "{}",
        "description": "HTTP status a page answers for a state it renders itself; the default "
        "get_http_status() reads the attribute state_attribute names. A view that declares none "
        "reads DJUST_CONFIG['http_status_of_state']; its own attribute (even {}) wins, never merged",
        "example": "http_status_of_state = {'not_found': 404, 'gone': 410}",
    },
    {
        "name": "state_attribute",
        "type": "str",
        "default": "'state'",
        "description": "Name of the attribute http_status_of_state is looked up by",
    },
    {
        "name": "permission_required",
        "type": "Optional[Union[str, List[Union[str, AnyOf]], AnyOf]]",
        "description": (
            "Django permission string(s) required to access this view: a list "
            "needs all of them, djust.auth.AnyOf(...) any one of them"
        ),
    },
    {
        "name": "login_url",
        "type": "Optional[str]",
        "description": "Override settings.LOGIN_URL for this view's auth redirect",
    },
]

#: Decorator metadata
DECORATORS: List[Dict[str, Any]] = [
    {
        "name": "@event_handler",
        "import": "from djust.decorators import event_handler",
        "description": "Mark method as an event handler with automatic signature introspection. "
        "Extracts params, types, and descriptions from the function signature.",
        "params": {
            "params": "Optional[List[str]] — explicit parameter list (overrides auto-extraction)",
            "description": "str — human-readable description (overrides docstring)",
            "coerce_types": "bool — auto-coerce string params to expected types (default: True)",
        },
        "usage": [
            "@event_handler\ndef search(self, value: str = '', **kwargs):",
            "@event_handler(description='Update quantity')\ndef update_item(self, item_id: int, quantity: int, **kwargs):",
        ],
    },
    {
        "name": "@push_handler",
        "import": "from djust.decorators import push_handler",
        "description": "Mark a method that ONLY server push may call "
        "(push_to_view(..., handler='name'), server_push). A browser event "
        "naming it is refused on every transport, as if the method "
        "did not exist. Not an event handler. The marker is INHERITED by overrides: "
        "an unmarked override of a marked method stays push-only (djust.V021 "
        "reports it). TypeError with @event_handler, @server_function, "
        "@permission_required, @rate_limit or any client-side decorator "
        "(debounce, throttle, cache, ...): server push enforces none of them, "
        "so check authorization in the handler. May sit above or below "
        "@staticmethod/@classmethod; put it topmost among ordinary decorators.",
        "params": {},
        "usage": [
            "@push_handler\ndef refresh_room(self, room: str = '', **kwargs):",
        ],
    },
    {
        "name": "@debounce",
        "import": "from djust.decorators import debounce",
        "description": (
            "Client-side debounce: the browser delays the send until `wait` seconds "
            "after the LAST event, so a burst of keystrokes reaches the server as one "
            "event carrying the last payload. `max_wait` forces a send while a burst "
            "is still arriving. Implemented in src/05-handler-rate-limit.js (#2656)."
        ),
        "params": {
            "wait": "float — seconds to wait (default: 0.3)",
            "max_wait": "Optional[float] — max seconds before forcing execution",
        },
        "usage": ["@debounce(wait=0.5)\ndef search(self, query: str = '', **kwargs):"],
    },
    {
        "name": "@throttle",
        "import": "from djust.decorators import throttle",
        "description": (
            "Client-side throttle: at most one send per `interval`. Both edges are "
            "honoured by default — the first event of a window sends immediately and "
            "events inside the window collapse into one trailing send carrying the "
            "last payload. Implemented in src/05-handler-rate-limit.js (#2656)."
        ),
        "params": {
            "interval": "float — minimum interval in seconds (default: 0.1)",
            "leading": "bool — execute on leading edge (default: True)",
            "trailing": "bool — execute on trailing edge (default: True)",
        },
        "usage": ["@throttle(interval=0.1)\ndef on_scroll(self, scroll_y: int = 0, **kwargs):"],
    },
    {
        "name": "@cache",
        "import": "from djust.decorators import cache",
        "description": "Client-side response caching with TTL.",
        "params": {
            "ttl": "int — cache time-to-live in seconds (default: 60)",
            "key_params": "Optional[List[str]] — params to include in cache key",
        },
        "usage": [
            "@cache(ttl=60, key_params=['query'])\ndef search(self, query: str = '', **kwargs):"
        ],
    },
    {
        "name": "@rate_limit",
        "import": "from djust.decorators import rate_limit",
        "description": "Server-side rate limiting using token bucket algorithm.",
        "params": {
            "rate": "float — tokens per second (default: 10)",
            "burst": "int — maximum burst capacity (default: 5)",
        },
        "usage": [
            "@rate_limit(rate=5, burst=3)\n@event_handler\ndef expensive_op(self, **kwargs):",
        ],
    },
    {
        "name": "@permission_required",
        "import": "from djust.decorators import permission_required",
        "description": "Require Django permission(s) to call this handler. "
        "Checked server-side before execution.",
        "params": {
            "perm": "Union[str, List[str]] — Django permission string(s)",
        },
        "usage": [
            '@permission_required("myapp.delete_item")\n@event_handler()\ndef delete_item(self, item_id: int, **kwargs):',
        ],
    },
    {
        "name": "state()",
        "import": "from djust.decorators import state",
        "description": "Descriptor for reactive state. Cleaner than setting attributes in mount(). "
        "Rendered in the template context by default (no get_context_data() needed) and "
        "triggers re-renders. Rendering is not a browser grant: the value reaches the "
        "client state payload only with client=True, and survives a reconnect only with "
        "persist=.",
        "params": {
            "default": "Any — default value for the state property",
            "default_factory": "Callable — builds a fresh default per instance (lists, dicts)",
            "persist": '"server" | "client" | None — persistence grant (explicit exposure)',
            "client": "bool — permit raw browser exposure (explicit exposure)",
            "render": "bool = True — False keeps the field out of the template context",
        },
        "usage": [
            "count = state(default=0)\nmessage = state(default='Hello')",
        ],
    },
    {
        "name": "@computed",
        "import": "from djust.decorators import computed",
        "description": "Computed property derived from state, read as self.<name> and "
        "auto-recalculated when state changes. Supply it to the template in "
        "get_context_data() like any other value.",
        "params": {},
        "usage": [
            "@computed\ndef count_doubled(self):\n    return self.count * 2",
        ],
    },
]

#: Server-side navigation methods available on LiveView instances
NAVIGATION_METHODS: List[Dict[str, str]] = [
    {
        "name": "live_patch",
        "signature": "self.live_patch(params=None, path=None, replace=False)",
        "description": "Update browser URL without remounting. Triggers handle_params().",
    },
    {
        "name": "live_redirect",
        "signature": "self.live_redirect(path, params=None, replace=False)",
        "description": "Navigate to a different LiveView over the existing WebSocket (no page reload).",
    },
]

#: Stream methods available on LiveView instances
STREAM_METHODS: List[Dict[str, str]] = [
    {
        "name": "stream",
        "signature": "self.stream(name, items)",
        "description": "Initialize a stream collection. Items are available as streams.<name> in template.",
    },
    {
        "name": "stream_insert",
        "signature": "self.stream_insert(name, item, at=-1)",
        "description": "Insert item into stream. at=-1 appends, at=0 prepends.",
    },
    {
        "name": "stream_delete",
        "signature": "self.stream_delete(name, item_or_id)",
        "description": "Delete item from stream by object or ID.",
    },
]

#: Push event method
PUSH_EVENT_METHODS: List[Dict[str, str]] = [
    {
        "name": "push_event",
        "signature": "self.push_event(event_name, payload=None)",
        "description": "Push a custom event to the client. "
        "Client receives via dj-hook handleEvent() or window event listener.",
    },
]

#: Optional mixins users can add to their LiveView
OPTIONAL_MIXINS: List[Dict[str, Any]] = [
    {
        "name": "PresenceMixin",
        "import": "from djust.presence import PresenceMixin",
        "description": "Track which users are currently viewing this page. "
        "Provides presence list and cursor tracking.",
    },
    {
        "name": "FormMixin",
        "import": "from djust.forms import FormMixin",
        "description": "Real-time form validation with Django forms. "
        "Validates on blur/change and shows inline errors.",
    },
    {
        "name": "ModelFormMixin",
        "import": "from djust.forms import ModelFormMixin",
        "description": "Edit one existing record: the route supplies pk, djust "
        "looks it up and checks access before building the form (ADR-035).",
    },
    {
        "name": "TenantMixin",
        "import": "from djust.tenants import TenantMixin",
        "description": "Multi-tenant support via Django Channels groups.",
    },
    {
        "name": "TenantScopedMixin",
        "import": "from djust.tenants import TenantScopedMixin",
        "description": "Scope DB queries to current tenant automatically.",
    },
    {
        "name": "PWAMixin",
        "import": "from djust.pwa import PWAMixin",
        "description": "Progressive Web App support (service worker, offline).",
    },
    {
        "name": "OfflineMixin",
        "import": "from djust.pwa import OfflineMixin",
        "description": "Offline-first support with queue and sync.",
    },
    {
        "name": "SyncMixin",
        "import": "from djust.sync import SyncMixin",
        "description": "Cross-tab state synchronization.",
    },
]

#: What reaches the template (the key keeps its 1.x name for consumers).
CONVENTIONS = {
    "public_private": {
        "description": "Explicit exposure (the default since 2.0): a field declared with "
        "state() renders in the template; no other attribute on self reaches it by itself, "
        "with or without a leading underscore. get_context_data() supplies the other names "
        "the template reads; a name nothing supplies renders empty, with no error. A leading "
        "underscore is a naming convention for internal state.",
        "examples": {
            "count = state(0)": "Declared — available as {{ count }} in template",
            "self.count = 0": "Server only — {{ count }} is empty until get_context_data() "
            "returns 'count'",
            "return {**super().get_context_data(**kwargs), 'count': self.count}": "Available "
            "as {{ count }} in template",
            "self._internal_cache": "Internal by convention — server only, like any attribute",
        },
    },
    "jit_serialization": {
        "description": "Django model instances and QuerySets are automatically serialized "
        "to dicts/lists using JIT (just-in-time) serialization. Only fields "
        "actually used in the template are serialized for performance. "
        "DJUST_CONFIG['jit_serialization'] = False turns it off: models are "
        "then serialized with every concrete field (minus the sensitive-field "
        "denylist) and no select_related/prefetch_related is added.",
    },
    "handler_naming": {
        "description": "Event handlers are called by the exact name in the dj-* attribute. "
        "Use @event_handler decorator for validation and metadata. Methods named "
        "on_*, toggle_*, update_*, etc. without @event_handler trigger "
        "a system check warning (djust.V004). Undecorated handle_* methods are "
        "not flagged: server push may call them, and browsers cannot (only "
        "@event_handler methods are client events). For a handler only server "
        "push may call, use @push_handler.",
    },
}


# ============================================================================
# Best Practices — comprehensive reference for AI code generation
# ============================================================================

BEST_PRACTICES = {
    "setup": {
        "description": "Minimal setup for a djust project",
        "settings": (
            "INSTALLED_APPS = ['djust', ...]\nASGI_APPLICATION = 'myproject.asgi.application'"
        ),
        "asgi": (
            "from django.core.asgi import get_asgi_application\n"
            "django_asgi_app = get_asgi_application()  # before importing djust\n"
            "from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler\n"
            "from djust.routing import live_session\n"
            "from channels.routing import ProtocolTypeRouter, URLRouter\n"
            "from channels.auth import AuthMiddlewareStack\n"
            "application = ProtocolTypeRouter({\n"
            "    # serves /static/ (client.js) under uvicorn/daphne in development\n"
            "    'http': ASGIStaticFilesHandler(django_asgi_app),\n"
            "    'websocket': AuthMiddlewareStack(URLRouter([\n"
            "        live_session('app/', include('myapp.urls')),\n"
            "    ])),\n"
            "})"
        ),
        "urls": (
            "from djust.routing import live_session\n"
            "urlpatterns = [live_session('myview/', MyView, name='myview')]"
        ),
    },
    "lifecycle": {
        "flow": (
            "mount() -> _refresh() -> get_context_data() -> template renders "
            "-> event -> handler -> _refresh() -> get_context_data() -> re-render"
        ),
        "example": (
            "class ItemListView(LiveView):\n"
            "    template_name = 'items/list.html'\n"
            "    search = state('')  # declared state renders in the template\n"
            "    filter = state('all')\n"
            "\n"
            "    def mount(self, request, **kwargs):\n"
            "        self._refresh()\n"
            "\n"
            "    def _refresh(self):\n"
            "        qs = Item.objects.all()\n"
            "        if self.search:\n"
            "            qs = qs.filter(name__icontains=self.search)\n"
            "        self._items = qs\n"
            "\n"
            "    def get_context_data(self, **kwargs):\n"
            "        # Derived and render-only values; declared fields are already in it.\n"
            "        context = super().get_context_data(**kwargs)\n"
            "        context['items'] = self._items  # QuerySet: Rust JIT serializes it\n"
            "        return context\n"
            "\n"
            "    @event_handler()\n"
            "    @debounce(wait=0.5)\n"
            "    def search_items(self, value: str = '', **kwargs):\n"
            "        self.search = value\n"
            "        self._refresh()"
        ),
    },
    "event_handlers": {
        "rules": [
            "All handlers MUST use @event_handler() decorator",
            "Declare the parameters the binding sends; manage.py check reports a mismatch (djust.T020)",
            "Under the legacy policy dj-input/dj-change also send field and _target, and dj-submit sends _target with the form fields: declare them or keep **kwargs",
            "Input/change events use 'value' parameter name",
            "Button arguments: dj-value-item-id:int='5' -> item_id=5 (data-* attributes are not arguments)",
            "Form submission: all fields as kwargs",
        ],
        "examples": {
            "input_event": (
                "@event_handler()\n"
                "def on_input(self, value: str = '', **kwargs):\n"
                "    self.text = value"
            ),
            "button_with_data": (
                "@event_handler()\n"
                "def delete(self, item_id: int = 0, **kwargs):\n"
                "    Item.objects.filter(id=item_id).delete()\n"
                "    self._refresh()"
            ),
            "form_submit": (
                "@event_handler()\n"
                "def submit(self, **form_data):\n"
                "    name = form_data.get('name')\n"
                "    email = form_data.get('email')"
            ),
            "debounced_search": (
                "@event_handler()\n"
                "@debounce(wait=0.5)\n"
                "def search(self, value: str = '', **kwargs):\n"
                "    self.query = value\n"
                "    self._refresh()"
            ),
            "throttled": (
                "@event_handler()\n"
                "@throttle(interval=1.0)\n"
                "def on_scroll(self, position: int = 0, **kwargs):\n"
                "    self.scroll_pos = position"
            ),
        },
    },
    "template_directives": {
        "click": '<button dj-click="increment">+1</button>',
        "click_with_data": '<button dj-click="delete" dj-value-item-id:int="{{ item.id }}">Delete</button>',
        "input": '<input type="text" dj-input="search" value="{{ query }}" />',
        "change": (
            '<select dj-change="filter">\n'
            '    <option value="all">All</option>\n'
            '    <option value="active">Active</option>\n'
            "</select>"
        ),
        "form_submit": (
            '<form dj-submit="save">\n'
            "    {%% csrf_token %%}\n"
            '    <input name="title" type="text" />\n'
            '    <button type="submit">Save</button>\n'
            "</form>"
        ),
        "keydown": '<input dj-keydown.enter="submit_search" />',
        "hook": '<div dj-hook="chart" id="chart-container"></div>',
        "update_ignore": '<div dj-update="ignore">User-controlled DOM here</div>',
        "keyed_list": (
            "{%% for item in items %%}\n"
            '<div data-key="{{ item.id }}">{{ item.name }}</div>\n'
            "{%% endfor %%}"
        ),
    },
    "jit_serialization": {
        "description": (
            "Hand a QuerySet to the template as a QuerySet, from get_context_data(): "
            "context['items'] = self._items. djust serializes the fields the template reads "
            "in Rust. An attribute alone (self.items = ...) never reaches the template."
        ),
        "correct": (
            "def _refresh(self):\n"
            "    self._items = Item.objects.filter(active=True)\n"
            "\n"
            "def get_context_data(self, **kwargs):\n"
            "    context = super().get_context_data(**kwargs)\n"
            "    context['items'] = self._items  # JIT happens here\n"
            "    return context"
        ),
        "wrong_examples": [
            "self.items = Item.objects.all()  # an attribute alone: {{ items }} renders empty",
            (
                "self.items = self._items; return super().get_context_data(**kwargs)"
                + "  # the 1.x idiom publishes nothing under explicit exposure"
            ),
            "self._items = list(Item.objects.all())  # never convert to list — disables JIT",
        ],
    },
    "crud_pages": {
        "description": (
            "For a list, record or form page, start with djust.generic: LiveListView, "
            "LiveDetailView, LiveCreateView, LiveUpdateView and LiveFormView have default "
            "templates, and the list keeps search, filters, sorting and paging in the URL. "
            "Scope get_queryset() on every view. Write a plain LiveView for any other page."
        ),
        "example": (
            "from djust.generic import LiveListView, LiveUpdateView\n"
            "from .models import Article\n"
            "\n"
            "class ArticleListView(LiveListView):\n"
            "    model = Article\n"
            '    list_display = ["title", "status"]\n'
            '    search_fields = ["title"]\n'
            '    filter_fields = ["status"]\n'
            '    object_url = "article-edit"  # a URL name, given the row\'s pk\n'
            "    login_required = True\n"
            "\n"
            "    def get_queryset(self):\n"
            "        return super().get_queryset().filter(author=self.request.user)\n"
            "\n"
            "class ArticleEditView(LiveUpdateView):\n"
            "    model = Article\n"
            '    fields = ["title", "body", "status"]\n'
            '    success_url = "article-list"\n'
            "    login_required = True\n"
            "\n"
            "    def get_queryset(self):\n"
            "        return super().get_queryset().filter(author=self.request.user)"
        ),
    },
    "islands": {
        "description": (
            "Give a slow or busy region of a page its own queries with @island: the method "
            "returns the context of the region's template, and the page places it by name. It "
            "loads again when a view value it reads changes, when a table it read is written, "
            "on self.<name>.refresh() and on poll, without rendering the rest of the page. "
            "lazy=True loads it when it scrolls into view."
        ),
        "example": (
            "from djust import LiveView, state\n"
            "from djust.islands import island\n"
            "\n"
            "class DashboardView(LiveView):\n"
            '    template_name = "shop/dashboard.html"  # places it with {{ revenue }}\n'
            "    login_required = True\n"
            '    period = state("week")\n'
            "\n"
            '    @island("shop/_revenue.html", lazy=True, poll=30)\n'
            "    def revenue(self):\n"
            '        return {"rows": Order.objects.for_period(self.period)}'
        ),
    },
    "forms": {
        "description": (
            "FormMixin validates a Django form in real time. To edit one existing "
            "record, use ModelFormMixin: the route supplies pk, and djust looks the "
            "record up and checks access before it builds the form (ADR-035)."
        ),
        "example": (
            "from django import forms\n"
            "from djust import LiveView\n"
            "from djust.forms import FormMixin\n"
            "\n"
            "\n"
            "class ContactForm(forms.Form):\n"
            "    email = forms.EmailField()\n"
            "    message = forms.CharField(widget=forms.Textarea)\n"
            "\n"
            "\n"
            "class ContactView(FormMixin, LiveView):\n"
            '    template_name = "contact.html"\n'
            "    form_class = ContactForm\n"
            "\n"
            "    def form_valid(self, form):\n"
            '        self.success_message = "Sent!"\n'
            "\n"
            "    def form_invalid(self, form):\n"
            '        self.error_message = "Please fix the errors below"'
        ),
        "edit_example": (
            "from django import forms\n"
            "from djust import LiveView\n"
            "from djust.forms import ModelFormMixin\n"
            "from .models import Article\n"
            "\n"
            "class ArticleForm(forms.ModelForm):\n"
            "    class Meta:\n"
            "        model = Article\n"
            '        fields = ["title", "body"]\n'
            "\n"
            "class ArticleEditView(ModelFormMixin[Article], LiveView):\n"
            '    template_name = "article_edit.html"\n'
            "    model = Article\n"
            "    form_class = ArticleForm\n"
            "    login_required = True\n"
            "\n"
            "    def get_queryset(self):\n"
            "        # Only the signed-in user's articles can be opened.\n"
            "        return super().get_queryset().filter(author=self.request.user)\n"
            "\n"
            "    def form_valid(self, form):\n"
            "        self.object = form.save()\n"
            '        self.success_message = "Saved!"'
        ),
    },
    "security": {
        "rules": [
            "Check auth in mount() and re-check in event handlers",
            "Use type hints for automatic coercion (item_id: int)",
            "Always {% csrf_token %} in forms",
            "Never use |safe filter on user-controlled variables",
            "Never use mark_safe(f'...') — use format_html() instead",
            "Use @permission_required for Django permission checks",
            "Use @rate_limit to prevent abuse on expensive handlers",
        ],
        "example": (
            "class SecureView(LiveView):\n"
            "    def mount(self, request, pk=None, **kwargs):\n"
            "        if not request.user.is_authenticated:\n"
            "            raise PermissionDenied('Login required')\n"
            "        if pk:\n"
            "            obj = MyModel.objects.get(pk=pk)\n"
            "            if obj.owner != request.user:\n"
            "                raise PermissionDenied('Not authorized')\n"
            "            self._obj = obj\n"
            "\n"
            "    @event_handler()\n"
            "    def delete(self, item_id: int = 0, **kwargs):\n"
            "        item = MyModel.objects.get(id=item_id)\n"
            "        if item.owner != self.request.user:\n"
            "            raise PermissionDenied\n"
            "        item.delete()"
        ),
    },
    "state_management": {
        "serialization": {
            "description": (
                "djust serializes view state for WebSocket transport. Only JSON-serializable "
                "values can be stored as instance attributes. Non-serializable objects "
                "(service clients, DB connections, file handles) cause runtime errors."
            ),
            "serializable": [
                "str, int, float, bool, None",
                "list, dict, tuple (with serializable contents)",
                "Django model instances (auto-serialized via JIT)",
                "QuerySets (auto-serialized via Rust JIT when get_context_data() returns them)",
                "datetime, date, time, Decimal, UUID (auto-coerced)",
            ],
            "not_serializable": [
                "Service/API clients (boto3.client, httpx.Client, requests.Session)",
                "Database connections or cursors",
                "File handles or sockets",
                "Thread/process objects",
                "Class instances with non-serializable attributes",
            ],
            "fix_pattern": (
                "# WRONG: storing service instance in state\n"
                "def mount(self, request, **kwargs):\n"
                "    self.s3_client = boto3.client('s3')  # Will fail on serialize\n"
                "\n"
                "# CORRECT: use a helper method\n"
                "def _get_s3_client(self):\n"
                "    return boto3.client('s3')\n"
                "\n"
                "def upload_file(self, **kwargs):\n"
                "    client = self._get_s3_client()  # Created fresh each call\n"
                "    client.upload_file(...)"
            ),
        },
    },
    "templates": {
        "required_attributes": {
            "description": (
                "djust templates require two data attributes on the root element for "
                "the VDOM diffing engine to function correctly."
            ),
            "attributes": [
                "dj-view: Identifies the view class for WebSocket routing",
                "dj-root: Marks the root element for VDOM patching scope",
            ],
            "example": (
                '<div dj-view="myapp.views.MyView" dj-root>\n  <!-- your template content -->\n</div>'
            ),
        },
    },
    "event_handler_signature": {
        "description": (
            "Declare the parameters the binding sends. Under the strict policy a "
            "closed, annotated signature is the contract and **kwargs is not needed. "
            "Under the legacy policy dj-input and dj-change also send `field` and "
            "`_target`, and dj-submit sends `_target` with the form fields, so "
            "declare them or keep **kwargs. `manage.py "
            "check` reports a binding its handler would reject as djust.T020."
        ),
        "correct": (
            '@event_handler(parameter_policy="strict")\n'
            "def delete_item(self, item_id: int):\n"
            "    Item.objects.filter(id=item_id).delete()"
        ),
        "wrong": (
            "@event_handler()\n"
            "def delete_item(self, **kwargs):  # a catch-all hides a misspelled parameter\n"
            '    Item.objects.filter(id=kwargs.get("itemid")).delete()'
        ),
    },
    "common_pitfalls": [
        {
            "id": 1,
            "problem": "Service instances stored in state",
            "why": (
                "Objects like boto3 clients, httpx.Client, or requests.Session are not "
                "JSON-serializable. djust serializes all view state for WebSocket transport, "
                "so storing these as self.client causes serialization errors."
            ),
            "solution": (
                "Use a helper method pattern: define a private method like _get_client() "
                "that creates the service instance on demand. Call it inside event handlers "
                "instead of storing the result on self."
            ),
            "related_doc": "docs/guides/services.md",
        },
        {
            "id": 2,
            "problem": "Missing dj-root attribute on template root element",
            "why": (
                "The VDOM diffing engine needs dj-root to identify the patch scope. "
                "Without it, DOM updates silently fail or produce incorrect diffs."
            ),
            "solution": (
                "Add both dj-view and dj-root to the outermost element "
                "(use the literal dotted path to your view class): "
                '<div dj-view="myapp.views.MyView" dj-root>'
            ),
            "related_doc": "docs/guides/template-requirements.md",
        },
        {
            "id": 3,
            "problem": "A binding sends parameters its handler does not declare",
            "why": (
                "Under the strict policy the browser sends only declared parameters "
                "and rejects the rest; under legacy, dj-input/dj-change also send field "
                "and _target and dj-submit sends _target, so an event a closed handler "
                "does not declare is rejected before the handler runs."
            ),
            "solution": (
                "Run manage.py check: djust.T020 names the binding and the handler. "
                "Declare the parameter, or keep **kwargs on legacy input handlers."
            ),
            "related_check": "djust.T020",
        },
        {
            "id": 4,
            "problem": "ASGI config without WebSocket routing",
            "why": (
                "djust requires both HTTP and WebSocket protocols. Using only "
                "get_asgi_application() handles HTTP but drops WebSocket connections."
            ),
            "solution": (
                "Use ProtocolTypeRouter with both 'http' and 'websocket' keys. "
                "Wrap websocket routes in AuthMiddlewareStack and URLRouter."
            ),
            "related_doc": "docs/guides/error-codes.md",
        },
        {
            "id": 5,
            "problem": "Static files returning 404 with ASGI servers",
            "why": (
                "ASGI servers like Daphne and uvicorn don't serve static files by default. "
                "Without proper static file handling, client.js and other assets return 404."
            ),
            "solution": (
                "Wrap the Django ASGI app with django.contrib.staticfiles.handlers.ASGIStaticFilesHandler "
                "(as the `djust new` scaffold's asgi.py does): `ASGIStaticFilesHandler(django_asgi_app)`. "
                "This intercepts static requests at the ASGI layer before Django middleware. Run collectstatic for production."
            ),
            "related_doc": "docs/guides/error-codes.md",
        },
        {
            "id": 6,
            "problem": "Search input without debouncing",
            "why": (
                "dj-input already debounces text fields 300ms by default, so a plain search box "
                "sends one event per typing pause. The problem shows when that is turned off "
                '(dj-debounce="0") or when each event is expensive enough that 300ms is too '
                "short: every keystroke or short pause then sends a WebSocket message and a "
                "full re-render, which floods the server and causes poor UX with flickering."
            ),
            "solution": (
                "Apply @debounce(wait=0.5) to the handler: the client collapses "
                "the keystroke burst into one send carrying the last value "
                '(#2656). The template-level `dj-debounce="500"` attribute does '
                "the same at the element. Optionally also guard server-side "
                "(cache the query, or ignore inputs shorter than N chars)."
            ),
            "related_check": "djust.Q001",
        },
        {
            "id": 7,
            "problem": "Converting QuerySets to lists before template rendering",
            "why": (
                "Calling list() on a QuerySet forces Python-side serialization, bypassing "
                "the Rust JIT engine that is 10-100x faster."
            ),
            "solution": (
                "Pass QuerySets directly. Store as self._items in _refresh(), and add it "
                "to the context in get_context_data(): context['items'] = self._items."
            ),
            "related_doc": "docs/guides/services.md",
        },
        {
            "id": 8,
            "problem": "Manually loading client.js in templates",
            "why": (
                "djust auto-injects client.js via middleware. Manual <script> tags cause "
                "double-loading, duplicate WebSocket connections, and race conditions."
            ),
            "solution": (
                "Remove any manual <script> tags for djust client.js. "
                "The middleware handles injection automatically."
            ),
            "related_doc": "docs/guides/template-requirements.md",
        },
    ],
}


def get_framework_schema() -> Dict[str, Any]:
    """
    Return complete static framework metadata.

    This does NOT require Django setup — it returns hardcoded metadata about
    the framework's directives, lifecycle, decorators, and conventions.

    Returns:
        Dict with keys: version, directives, lifecycle_methods, class_attributes,
        decorators, navigation_methods, stream_methods, push_event_methods,
        optional_mixins, data_attribute_types, conventions
    """
    return {
        "version": _get_version(),
        "directives": DIRECTIVES,
        "lifecycle_methods": LIFECYCLE_METHODS,
        "class_attributes": CLASS_ATTRIBUTES,
        "decorators": DECORATORS,
        "navigation_methods": NAVIGATION_METHODS,
        "stream_methods": STREAM_METHODS,
        "push_event_methods": PUSH_EVENT_METHODS,
        "optional_mixins": OPTIONAL_MIXINS,
        "data_attribute_types": DATA_ATTRIBUTE_TYPES,
        "conventions": CONVENTIONS,
    }


def get_surface_manifest() -> Dict[str, Any]:
    """
    Return a machine-readable manifest of djust's user-facing surface.

    Covers three axes that have drifted out of sync with reference docs in
    the past (#2064 — djust.org's ``/docs/directives/`` silently lacked the
    entire JS-commands family and both new hook attributes for months):

    - ``directives`` — every ``dj-*`` template directive, sourced verbatim
      from :data:`DIRECTIVES` (hand-curated, but kept honest by the parity
      canaries in ``python/djust/tests/test_surface_manifest_2064.py``).
    - ``js_commands`` — every public ``djust.js.JS`` chain method, DERIVED
      via introspection (``dir(JS)``) rather than hand-listed, so a new
      command can never be added to :mod:`djust.js` without automatically
      appearing here.
    - ``view_api`` — the public LiveView surface (lifecycle methods, class
      attributes, decorators, navigation/stream/push-event methods), reused
      verbatim from the sections :func:`get_framework_schema` already
      extracts — not reinvented.

    Consumed by downstream doc-generation / drift-detection tooling (e.g.
    djust.org CI diffing its directive-reference fixture against this
    manifest — phase 2 of #2064, tracked separately). Import directly:

        from djust.schema import get_surface_manifest
        manifest = get_surface_manifest()

    Does NOT require Django setup — mirrors :func:`get_framework_schema`'s
    framework-only contract (see ``djust.mcp.server.create_server``'s
    ``get_framework_schema`` tool, which imports and calls it with no
    ``django.setup()``). The one framework-internal import
    (``djust.js.JS``) is Django-import-safe: it only touches
    ``django.utils.safestring``, which does not require configured settings.

    Returns:
        Dict with keys: manifest_version, djust_version, directives,
        js_commands, view_api. Every list is sorted by name (or the string
        itself, for ``js_commands``) so repeat calls produce a stable diff.
    """
    from djust.js import JS

    def _sorted_by_name(entries: Any) -> List[Dict[str, Any]]:
        return sorted((dict(entry) for entry in entries), key=lambda d: d["name"])

    return {
        "manifest_version": 1,
        "djust_version": _get_version(),
        "directives": _sorted_by_name(DIRECTIVES),
        "js_commands": sorted(m for m in dir(JS) if not m.startswith("_")),
        "view_api": {
            "lifecycle_methods": _sorted_by_name(LIFECYCLE_METHODS),
            "class_attributes": _sorted_by_name(CLASS_ATTRIBUTES),
            "decorators": _sorted_by_name(DECORATORS),
            "navigation_methods": _sorted_by_name(NAVIGATION_METHODS),
            "stream_methods": _sorted_by_name(STREAM_METHODS),
            "push_event_methods": _sorted_by_name(PUSH_EVENT_METHODS),
        },
    }


# ============================================================================
# Project Schema — requires Django setup (introspects live classes)
# ============================================================================


def get_project_schema() -> Dict[str, Any]:
    """
    Return project-specific metadata by introspecting all LiveView subclasses.

    Requires Django to be set up (apps loaded). Discovers all user-defined
    LiveViews and LiveComponents, extracts their handlers, state, templates,
    and configuration.

    Returns:
        Dict with keys: views, components, routes
    """
    views = []
    components = []

    try:
        from djust.live_view import LiveView
        from djust.management.commands.djust_audit import (
            _walk_subclasses,
            _is_user_class,
        )

        for cls in _walk_subclasses(LiveView):
            if not _is_user_class(cls):
                continue
            views.append(_extract_view_schema(cls, [LiveView]))
    except ImportError:
        logger.debug("LiveView not available — skipping view introspection")

    try:
        from djust.components.base import LiveComponent
        from djust.management.commands.djust_audit import (
            _walk_subclasses,
            _is_user_class,
        )

        for cls in _walk_subclasses(LiveComponent):
            if not _is_user_class(cls):
                continue
            components.append(_extract_view_schema(cls, [LiveComponent]))
    except ImportError:
        logger.debug("LiveComponent not available — skipping component introspection")

    routes = _extract_routes()

    return {
        "views": views,
        "components": components,
        "routes": routes,
    }


def _extract_view_schema(cls: type, base_classes: list) -> Dict[str, Any]:
    """Extract schema metadata from a single LiveView or LiveComponent class."""
    from djust.management.commands.djust_audit import (
        _get_handler_metadata,
        _extract_exposed_state,
        _extract_auth_info,
        KNOWN_MIXINS,
    )

    # Basic info
    module = getattr(cls, "__module__", "")
    class_name = cls.__qualname__
    full_path = "%s.%s" % (module, class_name)

    # Template. Only a string is a template (#4050). A class statement can no
    # longer declare a state() field under either name (#4070), but a property,
    # a state() assigned to the class afterwards or a super()-skipping mixin's
    # field still reaches here (test_reserved_state_names_4070.py).
    raw_template = getattr(cls, "template_name", None)
    template: Any = raw_template if isinstance(raw_template, str) else None
    if template is None and isinstance(getattr(cls, "template", None), str):
        template = "(inline)"

    # Mixins
    mixins = [c.__name__ for c in cls.__mro__ if c.__name__ in KNOWN_MIXINS]

    # Handlers
    handlers = []
    for name, meta in _get_handler_metadata(cls, base_classes=base_classes):
        eh = meta.get("event_handler", {})
        handler_info = {
            "name": name,
            "params": eh.get("params", []),
            "description": eh.get("description", ""),
            "accepts_kwargs": eh.get("accepts_kwargs", False),
            "decorators": {},
        }
        # Include decorator metadata
        for key in (
            "debounce",
            "throttle",
            "rate_limit",
            "cache",
            "permission_required",
        ):
            if key in meta:
                handler_info["decorators"][key] = meta[key]
        if "permission_required" in meta:
            # An AnyOf group is a tuple, which JSON would flatten into what
            # reads as "all of"; spell the groups out instead.
            from .auth.any_of import permission_spec_to_document

            all_of, any_of = permission_spec_to_document(meta["permission_required"])
            if any_of:
                handler_info["decorators"]["permission_required"] = {
                    "all_of": all_of,
                    "any_of": any_of,
                }
        handlers.append(handler_info)

    # Exposed state
    exposed_state = _extract_exposed_state(cls)

    # Auth
    auth = _extract_auth_info(cls)

    # Config
    config: Dict[str, Any] = {}
    tick = getattr(cls, "tick_every", None)
    if isinstance(tick, (int, float)) and not isinstance(tick, bool):
        config["tick_every"] = tick
    temp = getattr(cls, "temporary_assigns", None)
    if temp and isinstance(temp, (dict, list, tuple)):
        config["temporary_assigns"] = list(temp.keys()) if isinstance(temp, dict) else list(temp)

    return {
        "class": full_path,
        "module": module,
        "template": template,
        "mixins": mixins,
        "handlers": handlers,
        "exposed_state": {k: v["source"] for k, v in exposed_state.items()},
        "auth": auth,
        "config": config,
    }


def _extract_routes() -> List[Dict[str, str]]:
    """Extract URL routes that map to LiveView classes."""
    routes: List[Dict[str, str]] = []
    try:
        from django.urls import get_resolver

        resolver = get_resolver()
        _walk_url_patterns(resolver.url_patterns, "", routes)
    except Exception:
        logger.debug("Could not extract URL routes")
    return routes


def _walk_url_patterns(patterns: list, prefix: str, routes: List[Dict[str, str]]) -> None:
    """Recursively walk Django URL patterns to find LiveView routes."""
    for pattern in patterns:
        full_pattern = prefix + str(getattr(pattern, "pattern", ""))

        if hasattr(pattern, "url_patterns"):
            # URLResolver — recurse
            _walk_url_patterns(pattern.url_patterns, full_pattern, routes)
        elif hasattr(pattern, "callback"):
            callback = pattern.callback
            # Check if it's a LiveView class-based view
            view_class = getattr(callback, "view_class", None)
            if view_class:
                try:
                    from djust.live_view import LiveView

                    if issubclass(view_class, LiveView):
                        routes.append(
                            {
                                "pattern": "/" + full_pattern,
                                "view": "%s.%s"
                                % (
                                    view_class.__module__,
                                    view_class.__qualname__,
                                ),
                                "name": getattr(pattern, "name", None) or "",
                            }
                        )
                except (ImportError, TypeError):
                    pass  # Skip routes where LiveView import or subclass check fails


def _get_version() -> str:
    """Get the djust framework version."""
    try:
        from djust import __version__

        return __version__
    except (ImportError, AttributeError):
        return "unknown"
