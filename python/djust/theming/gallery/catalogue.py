"""
Component catalogue -- auto-generated documentation for each theme component.

Reads component contracts, template source, and CSS variable usage to build
rich per-component detail pages.

Supports both template-based components (24 contracted) and Python components
(all 169 djust-components).
"""

import logging
import importlib
import re
from typing import Any
from pathlib import Path

from django.utils.html import escape
from django.utils.safestring import SafeData

from djust._log_utils import sanitize_for_log
from djust.theming.contracts import COMPONENT_CONTRACTS

logger = logging.getLogger(__name__)

# Path to the default component templates shipped with the package.
_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "djust_theming"
_COMPONENTS_DIR = _TEMPLATES_DIR / "components"

# CSS files that define component styles.
_STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "djust_theming" / "css"

# Pattern to extract CSS custom property references: var(--name, ...)
_CSS_VAR_RE = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)")

# Every default component template, keyed by name, built once at import time
# from the files on disk. A lookup takes a name and hands back a path that came
# from the directory listing, so no path is ever assembled from the caller's
# string: an unknown name, "../x", an absolute path or an encoded separator is
# simply not a key. (A membership test on a set built from a glob, followed by
# ``_COMPONENTS_DIR / f"{name}.html"``, was safe too, but it still built the
# path from the caller's value; code scanning flagged it as py/path-injection,
# alerts #3085/#3086.)
_COMPONENT_TEMPLATES: dict[str, Path] = (
    {p.stem: p for p in sorted(_COMPONENTS_DIR.glob("*.html"))} if _COMPONENTS_DIR.exists() else {}
)


def get_component_template_source(component_name: str) -> str:
    """Read and return the raw HTML source of a default component template.

    Args:
        component_name: Component name, e.g. "button", "card".

    Returns:
        Template source as a string, or empty string if *component_name* is
        not a shipped component template.
    """
    template_path = _COMPONENT_TEMPLATES.get(component_name)
    if template_path is None:
        return ""
    # A template that is a symlink pointing outside the components directory
    # is refused rather than followed.
    if not template_path.resolve().is_relative_to(_COMPONENTS_DIR.resolve()):
        logger.warning(
            "Refusing component template %s: it resolves outside %s",
            sanitize_for_log(component_name),
            _COMPONENTS_DIR,
        )
        return ""
    return template_path.read_text()


def extract_css_variables(source: str) -> list[str]:
    """Extract unique CSS custom property names from a source string.

    Searches for ``var(--name)`` patterns and returns a deduplicated,
    sorted list of variable names.

    Args:
        source: CSS or HTML source text.

    Returns:
        Sorted list of unique CSS variable names, e.g. ["--background", "--primary"].
    """
    matches = _CSS_VAR_RE.findall(source)
    return sorted(set(matches))


def _get_component_css_variables(component_name: str) -> list[str]:
    """Extract CSS variables used by a component from the CSS files.

    Searches ``components.css`` and ``base.css`` for class selectors that
    match the component name and returns all ``var(--name)`` references
    found in matching rule blocks.
    """
    # Map component names to CSS class prefixes
    class_prefix_map = {
        "button": "btn",
        "card": "card",
        "alert": "alert",
        "badge": "badge",
        "input": "input",
        "modal": "modal",
        "dropdown": "dropdown",
        "tabs": "tab",
        "table": "table",
        "pagination": "pagination",
        "select": "select",
        "textarea": "textarea",
        "checkbox": "checkbox",
        "radio": "radio",
        "breadcrumb": "breadcrumb",
        "avatar": "avatar",
        "toast": "toast",
        "progress": "progress",
        "skeleton": "skeleton",
        "tooltip": "tooltip",
        "nav_item": "nav-link",
        "nav_group": "sidebar",
        "nav": "navbar",
        "sidebar_nav": "sidebar",
    }

    css_prefix = class_prefix_map.get(component_name, component_name)
    all_vars: set[str] = set()

    for css_file in ("components.css", "base.css"):
        css_path = _STATIC_DIR / css_file
        if not css_path.is_file():
            continue
        content = css_path.read_text()
        # Find all rule blocks that contain the component's class prefix
        # Simple approach: scan whole file for var() refs in lines near the class
        in_matching_block = False
        brace_depth = 0
        for line in content.splitlines():
            if f".{css_prefix}" in line and "{" in line:
                in_matching_block = True
                brace_depth = 0
            if in_matching_block:
                brace_depth += line.count("{") - line.count("}")
                all_vars.update(_CSS_VAR_RE.findall(line))
                if brace_depth <= 0:
                    in_matching_block = False

    # Also check the template source for inline var() references
    template_source = get_component_template_source(component_name)
    if template_source:
        all_vars.update(_CSS_VAR_RE.findall(template_source))

    return sorted(all_vars)


_COMPONENT_DESCRIPTIONS = {
    # These entries are template-only components, so there is no Python class
    # docstring to use as their one-line catalogue description. Keep the
    # prose next to the catalogue contract rather than silently showing a
    # component card with no explanation.
    "interactive_dropdown_menu": (
        "A menu that owns its open, keyboard and selection state and sends the "
        "view one typed callback per valid choice (ADR-034)."
    ),
    "checkbox": "Checkbox input with a label, description, and validation state.",
    "input": "Text input with a label, help text, and validation state.",
    "radio": "Radio-group input for choosing one value from a set.",
    "select": "Select input with options, labels, and validation support.",
    "textarea": "Multiline text input with a label and validation state.",
    "nav": "Navigation container for links and the current active state.",
    "nav_group": "Grouped navigation section with a heading and nested items.",
    "nav_item": "Single navigation link with active and disabled states.",
    "sidebar_nav": "Sidebar navigation list with grouped items and active state.",
    "table": "Semantic table wrapper for headers, rows, and responsive data.",
    "server_event_toast": "Server-event helper for delivering toast notifications.",
}

# Components whose contract is useful but cannot render a standalone example.
# The detail page shows this explanation beside the generic empty preview so a
# missing thumbnail is not mistaken for a broken component.
_COMPONENT_PREVIEW_NOTES = {
    "form_validation": (
        "This module provides validation helpers used by form fields rather than "
        "a standalone renderable surface."
    ),
    "image_lightbox": (
        "The lightbox is opened by an image trigger supplied by the host page, "
        "so it has no standalone preview."
    ),
    "server_event_toast": (
        "This is a server-event helper, not a renderable component. Use it with "
        "a toast surface in the view that owns the event."
    ),
    "bottom_sheet": (
        "The sheet requires a host trigger and viewport-level overlay context, "
        "so it has no standalone preview."
    ),
    "export_dialog": (
        "The dialog requires a host action and export payload, so it has no standalone preview."
    ),
    "prompt_editor": (
        "This composed editor receives its state from the host view, so it has "
        "no standalone preview."
    ),
    "tour": (
        "The tour requires host-page anchors and a current step, so it has no standalone preview."
    ),
}


def component_description(component_name: str) -> str:
    """Return the concise description shown on cards and detail pages.

    Python components use the first line of their class docstring. Components
    without a Python class use the explicit catalogue prose above; unknown
    names still return ``""`` rather than inventing documentation.
    """
    from .component_registry import _load_component_class

    cls, _ = _load_component_class(component_name)
    doc = (getattr(cls, "__doc__", None) or "").strip() if cls is not None else ""
    if not doc:
        return _COMPONENT_DESCRIPTIONS.get(component_name, "")
    first = doc.splitlines()[0].strip()
    return first if len(first) <= 140 else first[:137].rstrip() + "…"


def component_preview_note(component_name: str) -> str:
    """Explain why a known component does not have a standalone example."""
    return _COMPONENT_PREVIEW_NOTES.get(component_name, "")


_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,15}$")


def playground_options(examples: list[dict]) -> list[dict]:
    """The example kwargs a reader can flip in the playground.

    Derived from the examples themselves rather than a per-component table:
    a string kwarg that takes at least two distinct short values across the
    examples (``variant``: primary / secondary / …, ``size``: sm / md / lg)
    or a bool one becomes a row of chips. Long strings (labels, content) and
    structured values (lists of items) are not options — changing them is
    editing the example, not exploring the component.
    """
    seen: dict[str, list] = {}
    for example in examples:
        for key, value in example.items():
            if key.startswith("slot_"):
                continue
            # A token (`primary`, `sm`, `top-left`), not prose: a label such
            # as `text="Primary"` also varies across examples but is content.
            if isinstance(value, bool) or (isinstance(value, str) and _TOKEN_RE.match(value)):
                seen.setdefault(key, [])
                if value not in seen[key]:
                    seen[key].append(value)
    options = []
    for key, values in seen.items():
        if all(isinstance(v, bool) for v in values):
            options.append({"key": key, "values": [False, True]})
        elif len(values) >= 2 and all(isinstance(v, str) for v in values) and len(values) <= 8:
            options.append({"key": key, "values": values})
    return options


def build_catalogue_index_context() -> dict:
    """Build context data for the catalogue index page.

    Returns a dict with:
    - ``components``: flat list of all component dicts (for sidebar)
    - ``components_by_category``: list of {category, components} dicts
    - ``total_count``: total number of components
    """
    from .component_registry import get_all_components_with_metadata, COMPONENT_CATEGORIES

    all_components = get_all_components_with_metadata()

    # Enrich template components with contract data
    enriched = []
    for comp in all_components:
        name = comp["name"]
        comp = dict(comp)
        if name in COMPONENT_CONTRACTS:
            contract = COMPONENT_CONTRACTS[name]
            comp["required_count"] = len(contract.required_context)
            comp["optional_count"] = len(contract.optional_context)
            comp["slot_count"] = len(contract.available_slots)
            comp["a11y_count"] = len(contract.accessibility)
        comp["description"] = component_description(name)
        enriched.append(comp)

    # Group by category
    components_by_category = []
    for category in COMPONENT_CATEGORIES.keys():
        cat_comps = [c for c in enriched if c["category"] == category]
        if cat_comps:
            components_by_category.append(
                {
                    "category": category,
                    "components": cat_comps,
                    "count": len(cat_comps),
                }
            )

    return {
        "components": enriched,
        "components_by_category": components_by_category,
        "total_count": len(enriched),
    }


#: Components whose template renders no trigger of its own.
#:
#: Most components carry their own control: `tabs` has tab buttons, `dropdown`
#: has a trigger, `collapsible` has a header. A `modal` does not — by design,
#: its trigger belongs to the page that opens it, not to the dialog — so on a
#: catalogue page the preview was a closed dialog with nothing to open it and
#: no way to tell the component worked. The catalogue supplies the missing
#: control here.
#:
#: The markup dispatches the same event the component's descriptor listens for,
#: so this is the real server path rather than a demo-only shim.
#: Catalogue entries whose preview is a LiveView that owns interactive
#: components (ADR-034): the name maps to the canonical example view.
INTERACTIVE_ENTRIES = {
    "interactive_dropdown_menu": "djust.components.interactive_examples.DropdownMenuExample",
}

#: The component each interactive entry documents, and the outputs a host
#: subscribes to (``@<menu>.on.<output>``).
INTERACTIVE_COMPONENTS = {
    "interactive_dropdown_menu": ("djust.components.interactive", "DropdownMenu", ["selected"]),
}


def interactive_example_view(component_name: str) -> type:
    """The canonical example view an interactive entry serves (ADR-037 D2)."""
    module_path, _, class_name = INTERACTIVE_ENTRIES[component_name].rpartition(".")
    view: type = getattr(importlib.import_module(module_path), class_name)
    return view


def interactive_preview_html(component_name: str) -> str:
    """The example view's first render, through a real GET, for the index card."""
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.sessions.backends.signed_cookies import SessionStore
    from django.test import RequestFactory

    request = RequestFactory().get("/")
    request.user, request.session, request.tenant = AnonymousUser(), SessionStore(), None
    response = interactive_example_view(component_name)().get(request)
    if response.status_code != 200:
        return ""
    return _preview_fragment(response.content.decode())


_SCRIPT_RE = re.compile(r"<script\b.*?</script\b[^>]*>", re.S | re.I)
_ROOT_RE = re.compile(r"<div\b[^>]*\bdj-root\b[^>]*>(.*)</div>", re.S)
_WIRING_ATTR_RE = re.compile(r'\s(?:dj-[\w:.-]+|data-component-id|data-dj-[\w-]+)(?:="[^"]*")?')


def _preview_fragment(page_html: str) -> str:
    """The markup inside the example's root, with nothing live left in it.

    A card preview must not carry a second view root, the example's scripts or
    its parameter-contracts block: the client reads the first contracts block
    on the page, so an embedded one would describe the wrong view (#3134 review).
    """
    body = _SCRIPT_RE.sub("", page_html)
    match = _ROOT_RE.search(body)
    inner = match.group(1) if match else ""
    return _WIRING_ATTR_RE.sub("", inner).strip()


_CATALOGUE_TRIGGERS = {
    "modal": (
        '<button type="button" dj-click="toggle_modal" '
        'style="font: inherit; padding: 0.375rem 0.75rem; border-radius: 0.375rem; '
        "border: 1px solid hsl(var(--border)); background: hsl(var(--card)); "
        'color: hsl(var(--card-foreground)); cursor: pointer; margin-bottom: 0.75rem;">'
        "Open modal</button>"
    ),
}


def _render_template_examples(component_name: str, examples: list[dict]) -> list[dict]:
    """Render a template component's examples through its own tag.

    Returns ``[{"html": ..., "kwargs": ...}]`` in the shape the python branch
    already uses, so the page has one preview mechanism rather than two.
    A failure renders a visible message instead of nothing — the same contract
    `render_python_component_example` now honours.

    Through its **tag**, not its template: those are different programs. The
    template is written to be rendered by ``{% theme_progress %}`` and reads
    names the tag computes — ``percentage``, ``is_indeterminate``, ``css_prefix``,
    ``attrs``, ``slot_*``. Passing the example's kwargs straight to the template
    leaves those names unfilled, and Django's default ``string_if_invalid=""``
    turns an unfilled name into silence rather than an error: the progress
    preview read ``style="width: %"`` on the page while the same tag rendered
    ``width: 25.0%`` for any real caller. An empty string is indistinguishable
    from a correctly-rendered empty value, so nothing caught it.

    Rendering through the tag means the preview is the developer's own path, so
    a preview can no longer be wrong in a way the component is not.
    """
    from django.template import RequestContext

    from djust.theming.templatetags import theme_components

    tag = getattr(theme_components, f"theme_{component_name}", None)
    rendered = []
    for example in examples:
        try:
            if tag is not None:
                # `simple_tag` compiles to a node whose `render` calls the
                # wrapped function with the context first; calling it directly
                # is that same call without the template machinery.
                html = str(tag(RequestContext({}), **example))
            else:
                # No `theme_<name>` tag: nothing computes the derived context,
                # so the template is the only thing there is to render.
                from django.template.loader import render_to_string

                html = render_to_string(
                    f"djust_theming/components/{component_name}.html", dict(example)
                )
        except Exception as exc:
            logger.warning(
                "Could not render template component %s: %s",
                sanitize_for_log(component_name),
                sanitize_for_log(str(exc)),
            )
            html = (
                f'<div class="dj-component-preview-error" role="status">'
                f"<code>{escape(component_name)}</code> failed to render: "
                f"<code>{escape(type(exc).__name__)}: {escape(str(exc))}</code></div>"
            )
        # The trigger goes before the component's own markup, not inside it: a
        # modal's backdrop is `position: fixed`, so a control rendered within it
        # would be covered once the dialog opened.
        trigger = _CATALOGUE_TRIGGERS.get(component_name, "")
        rendered.append({"html": f"{trigger}{html}", "kwargs": example})
    return rendered


#: The stylesheets a catalogue page loads, with the label to show for each.
#: Derived from disk rather than hand-listed: a component's styling moves
#: between files, and a list maintained by hand is one that goes stale quietly.
_CSS_TREES: list[tuple[str, Path]] = [
    ("djust_theming", Path(__file__).resolve().parent.parent / "static" / "djust_theming" / "css"),
    (
        "djust_components",
        Path(__file__).resolve().parent.parent.parent
        / "components"
        / "static"
        / "djust_components",
    ),
]


def _classes_in(html: str) -> list[str]:
    """Every class the component's own markup uses, in first-seen order."""
    seen: dict[str, None] = {}
    for match in re.finditer(r'class="([^"]*)"', html):
        for cls in match.group(1).split():
            seen.setdefault(cls, None)
    return list(seen)


def styles_for(html: str) -> list[dict]:
    """Which stylesheets define the classes this markup uses, and where.

    Answers "what do I override to change how this looks?" with a file and a
    line rather than a shrug. A developer can read the rule they need to beat
    without grepping the package, and see which of the two `components.css`
    files (the theming one and the components app's) is actually in play.
    """
    classes = _classes_in(html)
    if not classes:
        return []

    patterns = {cls: re.compile(r"\." + re.escape(cls) + r"(?![\w-])") for cls in classes}
    found: list[dict] = []

    for label, tree in _CSS_TREES:
        if not tree.is_dir():
            continue
        for path in sorted(tree.rglob("*.css")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:  # pragma: no cover — unreadable file mid-scan
                continue
            hits: dict[str, int] = {}
            for lineno, line in enumerate(text.splitlines(), start=1):
                for cls, pattern in patterns.items():
                    if cls not in hits and pattern.search(line):
                        hits[cls] = lineno
            if hits:
                found.append(
                    {
                        "label": label,
                        "path": f"{label}/{path.relative_to(tree)}",
                        "classes": sorted(hits),
                        # Several classes routinely share a line
                        # (`.a { … }` and `.b { … }` written together), and a
                        # repeated line number reads as a mistake.
                        "lines": sorted(set(hits.values())),
                    }
                )

    # The file that styles most of the component is the one to start with.
    found.sort(key=lambda row: -len(row["classes"]))
    return found


def component_events(rendered_html: str) -> list[str]:
    """The server events a component's markup emits, in the order they appear:
    every ``dj-click`` / ``dj-change`` / ``dj-input`` / … name in the rendered
    example. These are the handlers a host view has to answer. Parsed by the
    same binding scanner ``manage.py check`` uses (ADR-037)."""
    from djust._internal.render.template_bindings import markup_event_names

    return markup_event_names(rendered_html or "")


def _is_event_param(name: str) -> bool:
    return name == "event" or name.endswith("_event")


#: Event parameters that do NOT name an event the view receives. A
#: ``stream_event`` / ``loading_event`` is what the SERVER pushes to the
#: component's client hook (``conversation_thread``'s ``new_message``,
#: ``content_loader``'s ``data_loaded``), the opposite direction.
_PUSH_EVENT_PARAMS = frozenset({"stream_event", "loading_event"})

#: Event parameters that name a BROWSER event the component dispatches on its
#: element for page scripts (``scroll_spy``'s ``active_event``,
#: ``djust:section_changed``); it never reaches the view (#4126).
_BROWSER_EVENT_PARAMS = frozenset({"active_event"})


def _source_literal(source: Any) -> Any:
    """A default in SOURCE form (``"'toggle_menu'"``) back to its value."""
    import ast

    try:
        return ast.literal_eval(source) if isinstance(source, str) else source
    except (ValueError, SyntaxError):
        return None


def _supplied_by_example(event: str, example: dict) -> bool:
    """Did the example put ``event`` into the markup itself?

    True when the name occurs inside caller-supplied data rather than as a
    value the component turns into an event: embedded in a larger string (the
    HTML ``content`` `loading_overlay` wraps) or anywhere in a nested
    structure (`dropdown_menu`'s per-item ``event`` keys). A top-level value
    EQUAL to the name — `multi_select(name="frameworks")`, which falls back to
    its name as the event — is the component's event, not example data.
    """

    def nested(value: Any) -> bool:
        if isinstance(value, str):
            return event in value
        if isinstance(value, dict):
            return any(nested(v) for v in value.values())
        if isinstance(value, (list, tuple)):
            return any(nested(v) for v in value)
        return False

    for key, value in example.items():
        if _is_event_param(key):
            continue
        if isinstance(value, str):
            if value != event and event in value:
                return True
        elif nested(value):
            return True
    return False


def contract_events(params: list, example: dict | None, rendered_html: str) -> list[str]:
    """The server events a component sends, for a host to answer.

    Two sources, because neither alone is true:

    * the markup of the first example — what it emits in the state shown,
      minus any name the example itself wrote into that markup; and
    * the component's own event parameters (``event``, ``*_event``), at the
      value the example passes or the default. Scraping alone missed every
      event emitted in a state the example does not show (`notification_center`
      with no notifications) or from a client hook (`kanban_board`'s
      ``kanban_move``).

    ``params`` are ``{"name", "default"}`` dicts with defaults in source form,
    as :func:`get_python_component_signature` returns them; pass ``[]`` for a
    template tag, whose events are what its markup sends. A parameter whose
    ``doc`` calls it a *prefix* (`tour`'s ``event``, which fires
    ``tour_next`` / ``tour_prev`` / ``tour_skip``) names no event itself and
    is skipped.
    """
    example = example or {}
    events = [
        name for name in component_events(rendered_html) if not _supplied_by_example(name, example)
    ]
    for param in params:
        name = param.get("name", "")
        if not _is_event_param(name) or name in _PUSH_EVENT_PARAMS | _BROWSER_EVENT_PARAMS:
            continue
        if "prefix" in str(param.get("doc") or param.get("description") or "").lower():
            continue
        value = example[name] if name in example else _source_literal(param.get("default"))
        if isinstance(value, str) and value and value not in events:
            events.append(value)
    return events


def usage_with_events(
    snippet: str,
    events: list[str],
    *,
    descriptor_class: str = "",
    descriptor_event: str = "",
    demo_stubs: dict | None = None,
    class_name: str = "",
    example: dict | None = None,
) -> str:
    """Add the event side of the story to a usage snippet.

    A component that renders ``dj-click="set_rating"`` needs a host that
    answers it — that is the contract, and the part a reader copying the
    assignment alone would miss. Python-component handlers write to the
    component held in ``mount()`` (ADR-033), in a private attribute that
    ``get_context_data()`` hands to the template. Template-tag handlers write
    to view attributes that ``get_context_data()`` passes on to the tag. Known demo transforms supply the actual
    state transition, not a placeholder.
    """
    if not events and not descriptor_class:
        return snippet
    views_part, sep, template_part = snippet.partition("\n\n\n# my_template.html\n")
    lines = views_part.splitlines()
    # ``descriptor_class`` / ``descriptor_event`` are accepted for the callers
    # that pass them and ignored: the preview renders the PLAIN component
    # (``djust.components.components.accordion.Accordion``), and the class-
    # level descriptor of the same name is state-only — ``from
    # djust.components import Accordion`` resolved to it and ``{{ component }}``
    # rendered its state dict as text (#2926 review 🔴1). The plain form with
    # a handler stub (``_DESCRIPTOR_STUBS``) is what works for these eight.
    others = list(events)
    if others:
        if "from djust.decorators import event_handler" not in lines:
            lines.insert(2, "from djust.decorators import event_handler")
        # The strict parameter policy (the default since 2.0) requires every
        # handler parameter to be annotated; ``Any`` is the unchecked form.
        if "from typing import Any" not in lines:
            lines.insert(2, "from typing import Any")
        stubs = {e: (demo_stubs or {}).get(e) or [] for e in others}
        # Every kwarg some event drives, with the value it starts from.
        initial: dict = {}
        for event in others:
            for key, _expr, start_value in stubs[event]:
                initial.setdefault(key, start_value)
        keys = list(initial)

        if keys:
            # Use the same state owner that the generated template reads.
            owner = "self._component" if class_name else "self"
            if not class_name:
                # Template tags read view assigns, not a Python component.
                # Their default state may be absent from the example kwargs.
                template_lines = template_part.splitlines()
                added = []
                for key, value in initial.items():
                    assignment = f"        self.{key} = "
                    if not any(line.startswith(assignment) for line in lines):
                        added.append((key, f"{assignment}{value!r}"))
                    for index, line in enumerate(template_lines):
                        if line.startswith("{% theme_") and f"{key}=" not in line:
                            template_lines[index] = line.replace(" %}", f" {key}={key} %}}")
                if added:
                    # Into mount(), above get_context_data(), which must hand
                    # the new names to the template as well.
                    at = lines.index(_CONTEXT_DEF) - 1 if _CONTEXT_DEF in lines else len(lines)
                    lines[at:at] = [line for _key, line in added]
                    lines = _with_context_names(lines, [key for key, _line in added])
                template_part = "\n".join(template_lines)
            for event in others:
                uses_value = any("value" in expr for _k, expr, _s in stubs[event])
                params = "self, value: Any, **kwargs: Any" if uses_value else "self, **kwargs: Any"
                lines += ["", "    @event_handler()", f"    def {event}({params}):"]
                if stubs[event]:
                    for key, expr, _start in stubs[event]:
                        expr = expr.replace("self.component.", f"{owner}.")
                        lines.append(f"        {owner}.{key} = {expr}")
                else:
                    lines.append(
                        f"        pass  # your app acts on {event!r}; no component state moves"
                    )
        else:
            for event in others:
                lines += [
                    "",
                    "    @event_handler()",
                    f"    def {event}(self, value: Any = None, **kwargs: Any):",
                    f"        pass  # your app acts on {event!r}; no component state moves",
                ]
    return "\n".join(lines) + sep + template_part


def split_usage(snippet: str) -> dict:
    """``{"view": …, "template": …}`` — the two files the snippet shows."""
    views_part, _, template_part = snippet.partition("\n\n\n# my_template.html\n")
    return {"view": views_part.replace("# views.py\n", "", 1), "template": template_part}


def _py_literal(value: Any) -> str:
    """``repr(value)``, but a value marked safe is written ``mark_safe(...)``.

    Components HTML-escape string arguments that are not marked safe, so the
    copied example has to carry the ``mark_safe`` call for markup it passes.
    """
    if isinstance(value, SafeData):
        return f"mark_safe({str.__repr__(str(value))})"
    if isinstance(value, list):
        return "[" + ", ".join(_py_literal(v) for v in value) + "]"
    if isinstance(value, tuple):
        inner = ", ".join(_py_literal(v) for v in value)
        return "(" + inner + ("," if len(value) == 1 else "") + ")"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k!r}: {_py_literal(v)}" for k, v in value.items()) + "}"
    return repr(value)


#: The line a generated view's ``get_context_data`` opens with.
_CONTEXT_DEF = "    def get_context_data(self, **kwargs):"
_CONTEXT_CLOSE = "        }"


def _context_lines(names: dict) -> list[str]:
    """``get_context_data()`` for a generated view: the template gets these names.

    A view runs under explicit exposure unless it says otherwise, so a name the
    template reads has to be handed over here; an attribute alone renders empty.
    """
    if not names:
        return []
    return [
        "",
        _CONTEXT_DEF,
        "        return {",
        "            **super().get_context_data(**kwargs),",
        *[f'            "{name}": {source},' for name, source in names.items()],
        _CONTEXT_CLOSE,
    ]


def _with_context_names(lines: list[str], keys: list[str]) -> list[str]:
    """``lines`` with ``keys`` (view attributes) added to its ``get_context_data``."""
    entries = [f'            "{key}": self.{key},' for key in keys]
    entries = [entry for entry in entries if entry not in lines]
    if not entries:
        return lines
    if _CONTEXT_DEF not in lines:
        return lines + _context_lines({key: f"self.{key}" for key in keys})
    close = lines.index(_CONTEXT_CLOSE, lines.index(_CONTEXT_DEF))
    return lines[:close] + entries + lines[close:]


def _usage_snippet(
    component_name: str,
    component_type: str,
    examples: list[dict],
    class_name: str,
    import_line: str,
) -> str:
    """The two-file example a developer actually writes.

    The page used to show only the component in isolation —
    `progress(value=0, max=100, label=None, …)` then `component.render()` —
    which is not how any of this is used. A djust component is assigned in a
    LiveView and interpolated in a template; showing the assignment without the
    view it lives in, or the `{{ … }}` that renders it, documents the one part
    that was never in question.
    """
    first = dict(examples[0]) if examples else {}
    # Show the arguments that produce the example's own output, not the
    # signature's defaults: `value=0, label=None` documents nothing a reader can
    # picture, and it is not what the preview above shows.
    args = ", ".join(f"{k}={_py_literal(v)}" for k, v in first.items() if not k.startswith("slot_"))
    slot_args = [k for k in first if k.startswith("slot_")]

    if component_type == "template":
        # Keep every argument on the view: event handlers must update the same
        # value the tag reads, including scalar state such as is_open/active.
        # Passing slot content by name also preserves the demonstrated menu
        # without embedding quoted HTML or Python collections in tag syntax.
        on_view = first
        tag_args = " ".join(f"{key}={key}" for key in on_view)

        lines = [
            "# views.py",
            "from djust import LiveView",
            "",
            "",
            "class MyView(LiveView):",
            '    template_name = "my_template.html"',
            "",
            "    def mount(self, request, **kwargs):",
        ]
        if slot_args:
            lines.append("        # Slots contain trusted application markup, not user input.")
        for key, value in on_view.items():
            lines.append(f"        self.{key} = {_py_literal(value)}")
        if not on_view:
            lines.append("        pass")
        lines += _context_lines({key: f"self.{key}" for key in on_view})
        if any("mark_safe(" in line for line in lines):
            lines.insert(2, "from django.utils.safestring import mark_safe")
        lines += [
            "",
            "",
            "# my_template.html",
            "{% load theme_components %}",
        ]
        trigger = _CATALOGUE_TRIGGERS.get(component_name)
        if trigger:
            lines.append(trigger)
        lines.append(f"{{% theme_{component_name}{' ' + tag_args if tag_args else ''} %}}")
        return "\n".join(lines)

    if not import_line:
        return (
            f"# `{component_name}` defines no component class of its own. It ships\n"
            "# shared parts — mixins and helpers — that other components are built\n"
            "# from."
        )

    # A private attribute: the view holds the component, and get_context_data()
    # hands it to the template. A public attribute holding a component is an
    # error under explicit exposure (ADR-038 D-h), and a class-level plain
    # component is one object shared by every view of the class.
    assignment = (
        f"self._component = {class_name}({args})" if args else f"self._component = {class_name}()"
    )
    lines = [
        "# views.py",
        "from djust import LiveView",
        import_line,
    ]
    if "mark_safe(" in args:
        lines.append("from django.utils.safestring import mark_safe")
    lines += [
        "",
        "",
        "class MyView(LiveView):",
        '    template_name = "my_template.html"',
        "",
        "    def mount(self, request, **kwargs):",
        f"        {assignment}",
    ]
    if slot_args:
        lines.append("")
        lines.append("        # `" + "` / `".join(slot_args) + "` carry markup, so they are")
        lines.append("        # passed the rendered HTML rather than a value.")
    lines += _context_lines({"component": "self._component"})
    lines += [
        "",
        "",
        "# my_template.html",
        # `render()` marks the component's HTML safe, and the LiveView path
        # carries that mark to the template — no `|safe` needed.
        "{{ component }}",
    ]
    return "\n".join(lines)


def _module_path(component_name: str) -> str:
    """The module a python component's class is defined in, or ""."""
    from .component_registry import get_python_component_import

    module_path, _names = get_python_component_import(component_name)
    return module_path or ""


def _import_line(component_name: str) -> str:
    """The USAGE snippet's import line, or "" when there is nothing to import."""
    from .component_registry import get_python_component_import

    module_path, names = get_python_component_import(component_name)
    if not names:
        return ""
    # Some public names refer to descriptor classes, while the catalogue
    # previews their plain-renderer namesakes. An import that succeeds is not
    # enough: the example must instantiate the exact class it demonstrates.
    module = importlib.import_module(module_path)
    public = importlib.import_module("djust.components")
    source = (
        "djust.components"
        if all(getattr(public, name, None) is getattr(module, name) for name in names)
        else module_path
    )
    return f"from {source} import {', '.join(names)}"


def _first_class_name(component_name: str) -> str:
    """The class to instantiate in the snippet; "" when the module has none."""
    from .component_registry import get_python_component_import

    _module_path, names = get_python_component_import(component_name)
    return names[0] if names else ""


def build_catalogue_detail_context(component_name: str, *, render_examples: bool = True) -> dict:
    """Build context data for a single component's catalogue detail page.

    Handles both template-based (contracted) and Python components.

    Args:
        component_name: Component name, e.g. "button" or "spinner".

    Returns:
        Dict with contract info (or python signature), examples, and metadata.

    Raises:
        KeyError: If component_name is not recognized in either registry.
    """
    from .component_registry import (
        get_component_category,
        render_python_component_example,
        get_python_component_signature,
        PYTHON_COMPONENT_EXAMPLES,
        _COMPONENT_TO_CATEGORY,
    )

    if component_name in INTERACTIVE_ENTRIES:
        import inspect

        from django.template.loader import get_template

        from .component_registry import get_component_category

        from .component_registry import _default_source

        view_class = interactive_example_view(component_name)
        module = importlib.import_module(view_class.__module__)
        component_module, class_name, outputs = INTERACTIVE_COMPONENTS[component_name]
        component_class = getattr(importlib.import_module(component_module), class_name)
        markup = get_template(
            "djust_theming/catalogue/examples/%s.html" % component_name
        ).template.source
        return {
            "name": component_name,
            "display_name": component_name.replace("_", " ").title(),
            "category": get_component_category(component_name),
            "component_type": "interactive",
            "description": component_description(component_name),
            "usage_parts": {"view": inspect.getsource(module), "template": markup},
            "import_line": "from %s import %s" % (component_module, class_name),
            "class_name": class_name,
            "python_params": [
                {
                    "name": name,
                    "kind": param.kind.name,
                    "default": _default_source(param.default),
                    "annotation": (
                        str(param.annotation)
                        if param.annotation is not inspect.Parameter.empty
                        else ""
                    ),
                }
                for name, param in inspect.signature(component_class).parameters.items()
            ],
            "events": list(outputs),
        }

    if component_name not in COMPONENT_CONTRACTS and component_name not in _COMPONENT_TO_CATEGORY:
        raise KeyError(f"Unknown component: {component_name}")

    category = get_component_category(component_name)
    display_name = component_name.replace("_", " ").title()

    if component_name in COMPONENT_CONTRACTS:
        # Template-based component: full contract + examples
        contract = COMPONENT_CONTRACTS[component_name]
        template_source = get_component_template_source(component_name)
        css_variables = _get_component_css_variables(component_name)

        from .context import _EXAMPLE_BUILDERS

        builder = _EXAMPLE_BUILDERS.get(component_name)
        examples = builder() if builder else []
        # ``render_examples=False``: the LiveView's preview component renders
        # them (and derives ``styles``); rendering here too doubled every GET.
        rendered_examples = (
            _render_template_examples(component_name, examples) if render_examples else []
        )

        return {
            "name": component_name,
            "display_name": display_name,
            "category": category,
            "component_type": "template",
            "required_context": [
                {"name": v.name, "type": v.type, "default": v.default, "required": v.required}
                for v in contract.required_context
            ],
            "optional_context": [
                {"name": v.name, "type": v.type, "default": v.default, "required": v.required}
                for v in contract.optional_context
            ],
            "required_elements": [
                {"tag": e.tag, "attrs": e.attrs} for e in contract.required_elements
            ],
            "accessibility": [
                {
                    "description": a.description,
                    "selector_hint": a.selector_hint,
                    "attr": a.attr,
                    "value": a.value,
                }
                for a in contract.accessibility
            ],
            "available_slots": list(contract.available_slots),
            "template_source": template_source,
            "css_variables": css_variables,
            "examples": examples,
            # Rendered here rather than by a hand-written chain of
            # `{% if name == "button" %}…{% elif %}` in the template. That chain
            # covered 11 of these 24 components; every other one fell through to
            # an `{% else %}` that printed the invocation as text — so a section
            # headed LIVE PREVIEW showed `tabs(id=…, active=0)` for 13 of them.
            # The component's own template with the contract's example kwargs is
            # what the tag renders anyway, and it needs no per-component entry.
            "template_examples_html": rendered_examples,
            "template_path": f"djust_theming/components/{component_name}.html",
            "module_path": "",
            # Which stylesheets give this markup its look, and where in them.
            # Read off the rendered examples rather than a hand-kept table, so
            # a component that gains a class gains its stylesheet entry too.
            "styles": styles_for("".join(e["html"] for e in rendered_examples)),
            "usage_snippet": _usage_snippet(component_name, "template", examples, "", ""),
        }
    else:
        # Python component: render examples via dynamic import
        raw_examples = PYTHON_COMPONENT_EXAMPLES.get(component_name, [])
        # Annotated because the dict is heterogeneous (`html` is a string, the
        # others are the example's kwargs), and without it `e["html"]` infers
        # as a collection rather than a str at the `join` below.
        python_examples_html: list[dict[str, Any]] = []
        for kwargs in raw_examples if render_examples else []:
            html = render_python_component_example(component_name, kwargs)
            # Pre-render kwargs display string in Python to avoid Django template
            # resolving .items as a dict-key lookup instead of dict.items().
            kwargs_display = ", ".join(f"{k}={repr(v)}" for k, v in kwargs.items())
            python_examples_html.append(
                {
                    "html": html,
                    "kwargs": kwargs,
                    "kwargs_display": kwargs_display,
                }
            )

        # Get parameter signature
        python_params = get_python_component_signature(component_name) or []

        return {
            "name": component_name,
            "display_name": display_name,
            "category": category,
            "component_type": "python",
            # The USAGE snippet's import line, computed here rather than spelled
            # out in the template. The template used to hardcode
            # `from djust_components.components.<name> import <Name>`, and both
            # halves of that were wrong: `djust_components` is the static
            # namespace, not a package (so nothing imported at all), and the
            # class name is not always the snake→CamelCase of the module name
            # (`qr_code` defines `QRCode`; `form_validation` defines two
            # components; `server_event_toast` defines only a mixin).
            #
            # Derived from the module and emitted over the public
            # `djust.components` namespace, which resolves these lazily. Empty
            # when the module defines no component class, so the page documents
            # no import rather than a wrong one.
            "import_line": _import_line(component_name),
            "class_name": _first_class_name(component_name),
            "required_context": [],
            "optional_context": [],
            "required_elements": [],
            "accessibility": [],
            "available_slots": [],
            "template_source": "",
            "css_variables": [],
            "examples": [],
            "python_examples_html": python_examples_html,
            "python_params": python_params,
            # A python component renders itself, so there is no contract
            # template — the module is the source a reader would open.
            "template_path": "",
            "module_path": _module_path(component_name),
            "styles": styles_for("".join(e["html"] for e in python_examples_html)),
            "usage_snippet": _usage_snippet(
                component_name,
                "python",
                raw_examples,
                _first_class_name(component_name),
                _import_line(component_name),
            ),
        }


def get_component_coverage(theme_name: str, themes_dir: Path) -> dict:
    """Compute component coverage for a theme.

    Scans the theme's ``components/`` directory for template overrides and
    compares against ``COMPONENT_CONTRACTS``.

    Args:
        theme_name: Theme directory name.
        themes_dir: Root directory containing theme subdirectories.

    Returns:
        Dict with keys: ``overridden`` (list), ``inherited`` (list),
        ``coverage_pct`` (float).

    Raises:
        FileNotFoundError: If the theme directory does not exist.
    """
    theme_dir = Path(themes_dir) / theme_name
    if not theme_dir.is_dir():
        raise FileNotFoundError(f"Theme directory not found: {theme_dir}")

    comp_dir = theme_dir / "components"
    all_names = list(COMPONENT_CONTRACTS.keys())

    overridden = []
    if comp_dir.is_dir():
        for f in comp_dir.iterdir():
            if f.suffix == ".html":
                name = f.stem
                if name in COMPONENT_CONTRACTS:
                    overridden.append(name)

    overridden.sort()
    inherited = sorted(n for n in all_names if n not in overridden)
    total = len(all_names)
    coverage_pct = round(len(overridden) / total * 100, 1) if total > 0 else 0.0

    return {
        "overridden": overridden,
        "inherited": inherited,
        "coverage_pct": coverage_pct,
    }
