# ADR-045: Browser-local state and derived bindings

**Status**: Proposed
**Date**: 2026-12-01
**Deciders**: Project maintainers
**Evidence baseline**: `7a3a29e37` on `main`.
**Related**: [ADR-020](020-island-attribute-component-interop.md), [ADR-025](025-js-extension-sockets.md), [ADR-032](032-component-scoped-rendering.md), [ADR-034](034-component-scoped-events-and-bindings.md), [ADR-037](037-event-contract-checks-and-executable-documentation.md), [ADR-038](038-explicit-context-and-state-exposure.md).

## Context

Opening a panel, selecting a pre-rendered tab, or expanding a row can be a
browser-only interaction. djust [JS Commands](../website/guides/js-commands.md)
already handle these actions. When several elements depend on the same choice,
authors have to update each element in the command chain. A subsequent server
render can also rewrite those attributes.

Topcoat shows how a local signal can drive several bindings while an action
that needs data can run on the server. Apply that ownership distinction to
djust's existing HTML templates and command format. The browser can own a
selection among pre-rendered panels. The LiveView owns a filter that queries
records or changes the URL. [Topcoat's reactivity model](https://github.com/tokio-rs/topcoat/blob/v0.12.1/README.md#client-reactivity-without-the-boilerplate)

### What djust already provides

| Existing feature | What it handles |
| --- | --- |
| [Native controls and JS Commands](../website/guides/js-commands.md) | Browser-local actions such as opening a disclosure or applying a sequence of DOM changes. |
| [Hooks and ignored DOM](../website/guides/hooks.md) | App or widget code owns its state and DOM. Put the hook and its changing values on a patched wrapper around an ignored child. `dj-ignore-attrs` gives client code control over selected attributes. This is the supported contract that superseded the proposed `dj-island` attribute in [ADR-020](020-island-attribute-component-interop.md). |
| [Embedded and lazy LiveViews](../website/guides/multiple-views.md) | Independently mounted server-rendered regions. A lazy chart or chat widget can keep its own state, render and event routing. |
| [Component-scoped rendering](032-component-scoped-rendering.md) | Server-side component events can update only the component subtree when the scoped-render conditions hold. |
| [`{% dj_activity %}`](../website/guides/activity.md) | A server-rendered panel keeps its DOM, form values and scroll state when hidden. The activity runtime also gates work for hidden panels. |

[ADR-025](025-js-extension-sockets.md#non-goals) left a general client
reactivity engine out of djust. This proposal revisits that decision for
one case. A named browser-local value drives several presentation attributes
and the patch lifecycle reapplies those bindings. Native controls, JS command
chains and hooks can already produce the individual effects.

## Decision

Add an opt-in local scope to HTML. Give it named values and let elements derive
presentation from those values. Extend JS Commands with writes to the nearest
scope. A local command updates its bindings in the same browser turn and sends
no LiveView event. Each registered server handler keeps its normal validation
and authorization path.

The browser interprets data attributes and the existing command JSON. Django
and other djust hosts can emit the same markup. A host can add an authoring
helper without defining a second runtime protocol.

### Design criteria

- Keep the template readable. A reviewer should be able to follow the initial
  value, what changes it, and which elements depend on it from the template.
  Use native controls where they express the whole interaction.
- Declare the state once per widget. Derive every managed attribute from
  that state. Reuse the existing JS Command chain and view lifecycle.
  A Django authoring helper, if needed, derives both the initial HTML
  attributes and browser bindings from the same inputs.
- Maintain one contract for the allowed values, expressions, commands, and
  target attributes. Have the browser and checker consume the same contract
  data. Run shared valid and invalid fixtures against both implementations.

### Declaration and commands

The wire format below shows the rendered HTML.

```html
<section id="report-options" data-dj-local='{"open":false}'>
  <button type="button" aria-controls="report-options-panel"
          aria-expanded="false"
          data-dj-local-bind='{"aria-expanded":"open"}'
          dj-click='[["toggle_local",{"key":"open"}]]'>
    Display options
  </button>
  <div id="report-options-panel" hidden
       data-dj-local-bind='{"hidden":["not","open"]}'>
    <!-- The server renders the contents of this panel. -->
  </div>
</section>
```

- `data-dj-local` is a JSON object of named booleans or strings. The template
  renders the matching initial attributes so they are correct before hydration.
- `data-dj-local-bind` maps an allowed attribute to a boolean result. The
  accepted forms are a boolean key such as `"open"`, a boolean negation such
  as `["not","open"]`, and string comparison with `eq` or `ne`, such as
  `["eq","panel","data"]`. A tab and its panel can use opposite comparisons
  against the same key and value.
- `JS.set_local(key, value)` and `JS.toggle_local(key)` append operations to
  the existing command chain. Set requires a declared key and a value of its
  original type. Toggle requires a boolean key. Both resolve scope from the
  element that invoked the chain. A subsequent explicit `JS.push(...)`
  uses the existing event contract and its own arguments.
- The first version allows `hidden`, `aria-expanded`, `aria-pressed`, and
  `aria-selected`. Write `hidden` by presence and write ARIA booleans as
  `"true"` or `"false"`. Each binding owns one attribute on its own element.
  Interactive widgets still supply their usual keyboard and focus behavior.
- Bound JSON declarations to 2 KiB of UTF-8 each and scopes to 16 keys.
  Accept keys matching `[a-z][a-z0-9_]{0,31}`. Store keys in a `Map` and
  check types and operators explicitly. An invalid scope blocks lookup into
  an ancestor scope. An invalid binding or operation produces no write.
  Report static mistakes with a development diagnostic that omits values.

The command helpers belong in [the existing Python JS builder](../../python/djust/js.py)
and [its browser command executor](../../python/djust/static/djust/src/26-js-commands.js).
A host can emit command JSON directly, as in the example. Helpers that
interpolate values use the host's HTML attribute escaping.

### Scope and lifetime

Store each scope in a browser `WeakMap` keyed by its element. A scope belongs
to the active mounted view that owns that element. Lookup stops at the nearest
LiveView boundary, including embedded and sticky roots. Nested local scopes
shadow outer ones. Two rendered instances always have separate values, even
when their declarations match.

| Transition | Required behavior |
| --- | --- |
| First mount or a newly inserted scope | Seed from its declaration and apply its bindings. |
| Patch, server push, reconnect, or HTML recovery that preserves the scope element and its owning mount | Keep local values and apply bindings to new or changed targets. |
| Scope declaration changes | Seed that scope from its new declaration. Compare parsed keys and values so JSON ordering and spacing do not cause a reset. |
| Scope element is replaced, removed, or becomes owned by a different mount | End the old scope. A newly inserted element starts from its declaration. |
| Full reload or navigation to a new logical mount | Start fresh, including when navigation reuses a DOM container. A sticky child that retains its own mount retains its own scope. |

Authors use stable `dj-key` values for repeated scopes so djust can keep the
right DOM nodes when rows move. A binding belongs to the scope and mount that
own its element at the time it runs. Remove its subscription when that
ownership changes. Client values live only in browser memory. They do not
enter LiveView assigns, snapshots, local storage, or transport payloads.

### Reconcile with server patches

Treat a binding as an overlay of one presentation attribute. Keep the most
recent server value or absence for that attribute as its fallback. The patch
and morph attribute paths update the fallback from incoming operations or the
desired HTML, including when it equals the visible local value. Reapply the
local binding after mutation. If a surviving element loses its binding,
restore its latest fallback. A fresh element supplies its own fallback.
Keep one client writer per sink. An attribute claimed by `dj-ignore-attrs`
is ineligible for binding. Leave `dj-update="ignore"` subtrees to their
existing owner.
Keep visibility on a `data-djust-activity` wrapper under its existing
server contract. A local scope inside the panel can control its own
presentation.

Use the existing patch change records to discover inserted declarations and
recheck affected bindings. Use `reinitAfterDOMUpdate` for mount and full
recovery discovery. Reconcile existing overlays within the DOM update commit
when it uses a View Transition, before the browser captures the final state.
Use the view's existing lifecycle to close the old scope epoch on a new
mount. A normal patch on a view without declarations should take an early
return. A local write should visit only the bindings for the changed key.
[Patch and morph code](../../python/djust/static/djust/src/12-vdom-patch.js) · [DOM reinitialization](../../python/djust/static/djust/src/09-event-binding.js)

Use `data-dj-` for the declarations so existing VDOM attribute removal can
remove them. The legacy `dj-*` removal guard protects event attributes.
Keep the initial sink list within the attributes already skipped by the
browser and server DOM shape digests. Text and structural bindings would
require a separate decision about HTTP fallback patch integrity.
[Browser shape digest](../../python/djust/static/djust/src/12-vdom-patch.js) · [Server shape digest](../../python/djust/_render_digest.py)

### Optimistic writes

`set_local` and `toggle_local` accept `"optimistic": true`. Such a write is a
layer over the key's value, and belongs to the next `push` in the chain. The
client matches it to that event's `ref`, so the wire protocol does not change.

- An answer removes the layer, after the answer's DOM change, and sets the key
  to its declared value. The server's declaration is the only confirmation.
- An error, refusal, rate limit, lost connection or 10-second timeout removes
  the layer and shows the value under it. The scope element fires
  `djust:local-rollback`.
- Layers are ordered. The latest one shows, and a new declaration keeps the
  layers that still wait.
- A reply with `async_pending` moves the layer to the batch token, and
  `async_complete` settles it.
- An ordinary write to the key discards its layers.

The trust boundary below is unchanged: a guess reaches the server only as the
arguments of the explicit event.

### Trust boundary

Use a fixed interpreter with no evaluation of strings as code, general
selectors, or arbitrary attribute names. Local expressions can change only
the presentation sinks above on the declaring element. HTML, URL, form
value, and event attributes remain outside the interpreter. Templates emit
scope declarations from app-authored markup and may use values already
intended for the browser. The server controls which records and controls
appear in that markup. A hidden panel still contains its server-rendered data.

A server-side action still requires an explicit event. Its handler checks
every client-supplied argument and authorizes the action using the normal
event path. Local state cannot grant permission or trigger a server call by
changing a binding. These rules apply equally to WebSocket and HTTP transports.
[ADR-038](038-explicit-context-and-state-exposure.md)

### Checks and audit

Extend the existing Django template checks. Report malformed literal
declarations, unknown keys, incompatible types, and unsupported targets
with a source location and a suggested correction. When the scope and
initial values are literal, check that the initial HTML agrees with the
bindings. Check commands against their statically resolved scope. Use
rendered fixtures for dynamic markup and validate all markup in the client.
[ADR-037](037-event-contract-checks-and-executable-documentation.md)

Use the same template analysis in `djust_audit`. Report where a local scope
is declared, which presentation attributes it can change, and any explicit
server event in the same command chain. Use the existing handler audit for
that event. Report dynamic declarations as unresolved when the audit cannot
inspect them. Keep diagnostics free of state values, event payloads, and
browser click logs.

## Delivery and acceptance

The [tabs demo](../../examples/demo_project/djust_demos/templates/demos/local_tabs.html)
is at `/demos/local-tabs/` in the Django demo project. Both versions render through
one template and use djust's keyboard controls. The declarative side uses
native local commands and bindings written in the template.

1. Build a two-panel demo using existing JS Commands. Implement the parser,
   scoped store and two commands in a second version of the same demo.
   Verify that the new version declares selection once and keeps both
   panels and their controls in sync without app-authored lifecycle code.
   Compare the authoring effort with the existing version before adding
   code to the client bundle. Unit-test malformed JSON,
   unknown names, type mismatches, unsafe attribute names, duplicate widget
   instances, and nested-scope isolation.
2. Wire the store into the patch, morph, and view lifecycle. Test attribute
   removal and ownership handoff, keyed moves, server pushes, reconnect,
   full HTML recovery, nested and sticky views, and navigation to a new
   logical mount. Exercise WebSocket and HTTP fallback. Assert that a local
   change leaves the DOM shape digest stable and that a normal server patch
   still applies with the panel open.
3. Use one executable example for documentation and capability discovery.
   Demonstrate that an invalid fixture produces a source-located finding
   and that the audit reports the binding without exposing its values.
   In a browser, verify the default HTML, keyboard activation,
   synchronized visibility and ARIA state, and no event frame or POST for a
   local-only action. Verify that a separate server-backed search sends its
   normal typed event and still honors permissions. Measure the change in
   the minified, gzipped client against the repository's client budget.

## Alternatives considered

- Native disclosure controls and ordinary JS Command chains remain useful
  for isolated actions. Named local state makes several outputs follow the
  same value and gives the runtime a way to restore them after a patch.
- A general signal expression compiler would cover more computations. It
  would also require a language and a larger runtime. The fixed binding
  forms above cover the first disclosure and tab examples.
- Server-side state offers a single authority for persisted data and
  application decisions. Using a LiveView event for presentation-only
  changes adds a request to each click. A future proposal for transferring
  browser state to the server would need its own contract.
