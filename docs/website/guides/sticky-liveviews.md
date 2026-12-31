---
title: "Sticky LiveViews"
slug: sticky-liveviews
section: guides
order: 6.8
level: intermediate
description: "Keep a LiveView mounted across live_redirect navigations — audio players, sidebars, notification centers, app-shell widgets"
---

# Sticky LiveViews

djust LiveViews normally unmount and re-mount on every ``live_redirect``.
Sticky LiveViews opt specific children out of that lifecycle: mark the
class with ``sticky = True``, embed it via ``{% live_render ... sticky=True %}``,
and declare a ``<div dj-sticky-slot="...">`` in each destination layout
where it should re-attach. State, form values, scroll, focus, and
background tasks all survive the navigation — the Python instance is
the same object before and after.

Use this for app-shell widgets: audio players, sidebars, notification
centers, wizard preview panes, anything that must not flicker when the
user clicks between pages.

See also: [ADR-011](../../adr/011-sticky-liveviews.md) for the full
wire protocol, security model, and failure-mode catalog.

## Quick start

Persistent audio player across Dashboard and Settings.

### 1. Define the sticky LiveView class

You can either set `sticky = True` on a `LiveView` or inherit from the `StickyLiveView` convenience base class (which sets `sticky = True` for you). For a ready-made global background-task tray built on `StickyLiveView` + `LiveTaskMixin`, see [`LiveTaskTrayView`](live-tasks.md#global-sticky-task-tray-across-pages).

```python
# myapp/views.py
from djust import StickyLiveView, state
from djust.decorators import event_handler

class AudioPlayerView(StickyLiveView):
    sticky_id = "audio-player"  # required for sticky=True embeds (no default)
    template_name = "myapp/audio_player.html"
    track_title = state("Nothing playing")
    is_playing = state(False)

    @event_handler
    def toggle_play(self):
        self.is_playing = not self.is_playing
```

### 2. Embed it in a page template

```django
{# myapp/templates/myapp/dashboard.html #}
{% load live_tags %}
<div dj-root>
    <h1>Dashboard</h1>
    <div class="metrics">...</div>

    {% live_render "myapp.views.AudioPlayerView" sticky=True %}
</div>
```

The tag validates at render time that ``AudioPlayerView.sticky == True``
(raises ``TemplateSyntaxError`` if not) and emits a wrapper:

```html
<div dj-view dj-sticky-view="audio-player" dj-sticky-root
     data-djust-embedded="audio-player">
    <!-- AudioPlayerView's rendered HTML -->
</div>
```

> **Do not add `dj-view` to a sticky child's own template.** The
> `{% live_render ... sticky=True %}` wrapper above already provides the
> `dj-view` binding. If the child template *also* declares its own `dj-view`
> on its root, the rendered page ends up with a **nested, duplicate
> `dj-view`** inside the wrapper — the child's client-side mount breaks and
> its `dj-click` / `dj-input` events silently don't bind. This is a subtle
> footgun because a normal *page* view's root *does* carry `dj-view="<path>"`
> (stamped automatically on `<div dj-root>`, or written explicitly). The rule for sticky children is the opposite:
>
> | View kind | Root `dj-view`? |
> |---|---|
> | Normal page view (routed via a URL) | **Not needed** — `<div dj-root>` is enough; the server stamps `dj-view` onto it with the rendering view's path. Writing `dj-view` explicitly is allowed but redundant |
> | Sticky child (`{% live_render ... sticky=True %}`) | **Must NOT declare it** — the wrapper provides it |
>
> So `AudioPlayerView`'s template (`myapp/audio_player.html`) should look like
> this — a plain root, no `dj-view`:
>
> ```django
> {# myapp/templates/myapp/audio_player.html — NO dj-view here #}
> <div class="audio-player">
>     <p>Now playing: <strong>{{ track_title }}</strong></p>
>     <button dj-click="toggle_play">{% if is_playing %}Pause{% else %}Play{% endif %}</button>
> </div>
> ```
>
> The [`djust.V012` system check](#v012-system-check) flags this footgun at
> `manage.py check` time so you catch it before it ships.

### 3. Declare the slot in other layouts

```django
{# myapp/templates/myapp/settings.html #}
<div dj-root>
    <h1>Settings</h1>
    <form>...</form>

    <div dj-sticky-slot="audio-player"></div>
</div>
```

When the user navigates Dashboard → Settings via ``live_redirect``,
the audio player's DOM subtree detaches from Dashboard's output,
survives the tear-down, and re-attaches at the ``dj-sticky-slot`` in
Settings. Same ``<audio>`` element, same playback position, same
Python instance — ``is_playing`` and ``track_title`` unchanged.

### Return-trip navigation (Dashboard → Settings → Dashboard)

The destination page can declare the same sticky inline via
``{% live_render ... sticky=True %}`` even when it's *also* the page
that originally mounted the sticky. As of v0.9.0 (ADR-014), the tag
auto-detects the carried-over survivor at template-render time, emits
a ``<dj-sticky-slot>`` placeholder rather than a fresh subtree, and
re-registers the survivor onto the new parent without re-running its
``mount()``. Dashboard → Settings → Dashboard preserves the audio
playback identical to Dashboard → Settings → Reports.

The only path that fresh-mounts a sticky is the one where the consumer
genuinely has no survivor — first navigation, HTTP GET / hard reload,
or after an intermediate page that omitted the slot AND the inline tag
(see "What happens when a slot is missing" below).

### Explicit exposure: the destination renders the child

A sticky child with `exposure_policy = "explicit"` is carried only by the
destination's own `{% live_render ... sticky=True %}`. A bare
`<div dj-sticky-slot>` does not re-attach it: slot markup carries no
class or inputs, so it cannot show which child it is asking for, and the
child is dropped.

The destination may be on another route and have another parent class.
The preserved instance is re-attached when all of these match the page it
left:

- the child class and its `state()` declarations, and the `sticky_id`;
- the `{% live_render %}` keyword arguments (its mount inputs), except those
  named in `sticky_update_inputs`, which the carried child receives through
  `_on_sticky_update` (it is then re-rendered right after the mount frame);
- the nesting depth: a child the destination renders at a different depth
  (inside another embedded view instead of directly in the page, or the
  other way round) is not carried;
- the session, the user and the tenant.

Anything else mounts a fresh child: different inputs, a session that
expired or was replaced, another user or tenant. A child mounted on a
page without a session, or under a legacy-exposure parent, is never
carried to another page.

The destination re-runs the child's authorization, as for any preserved
child (see "Auth re-check semantics" below). The views the child embeds
move with it, each re-authorized against the destination request as a
fresh embed would be; if any of them is refused, or is a legacy-exposure
view, the child is not carried and the destination renders a fresh one.
Then the `state(..., persist="server")` fields of the child and of the
views it embeds are stored under the destination page, all in one session
write: either every one of them is stored there, or none is.

What the user sees when it goes wrong:

- **A nested view is refused:** the child is not carried, and the
  destination renders a fresh one (which runs the same checks as any new
  embed).
- **The child itself is refused, or its state cannot be stored:** the
  destination does not render. The client receives an error frame
  ("Failed to display content. Please refresh the page."), as for any
  page whose render fails. The child is discarded with its
  `_on_sticky_unmount()` hook.
- **The destination fails to mount for any reason** (its `mount()`
  raises, its auth refuses, its template fails): every sticky child staged
  for it is discarded.

A discarded child is never picked up by a later page, mount,
`mount_batch` or `url_change` on the same connection.

### Live mounts and the page shell

A live mount of an explicit `template_name` page renders the whole page
once, as the HTTP GET does, only to register the children its page shell
(the part outside `dj-root`) embeds. djust skips that render when no
template of the page can embed a child. It reads every template the page
is built from (the `{% extends %}` parents and `{% include %}` partials)
and skips the render only when none names `live_render` and every
`{% load %}` is of a library that cannot embed one:

- Django's own libraries and djust's `live_tags`, `djust_components`,
  `djust_flash` and `theme_tags` (the templates djust's libraries render,
  such as an overridden `djust_components/toast.html`, are read too; a
  file that uses the catalogue's `component_preview` or
  `component_thumbnail` keeps the render);
- a library that registers only filters, or the filters loaded from one
  with `{% load name from library %}`;
- a library your project lists in `DJUST_CONFIG`:

```python
# Template tag libraries whose tags never embed a child view.
DJUST_CONFIG = {"childless_tag_libraries": ["myapp_tags"]}
```

List only libraries whose tags never render `{% live_render %}`, or a
template that does: a page-shell child of a skipped render is not
registered, so its events have no view to reach.

A library can also vouch for itself, without a project setting, by marking
its `Library` object:

```python
register = template.Library()
register.djust_childless = True
```

The same caveat applies. Inclusion-tag templates are not scanned for
`{% live_render %}`; in DEBUG, check `C044` warns about an `inclusion_tag`
in a marked library.

## The `sticky` class attribute

Two class attributes control sticky behavior:

| Attribute | Default | Meaning |
|---|---|---|
| `sticky` | `False` | Opt-in. Must be `True` for `{% live_render ... sticky=True %}` to accept this class. |
| `sticky_id` | `None` — **required** for `sticky=True` embeds; `{% live_render ... sticky=True %}` raises `TemplateSyntaxError` if it is unset | Stable identifier shared server ↔ client. Keys the stash on the client and the `_sticky_preserved` dict on the server. |

Why two attributes? The class decides whether preservation is *possible*
(`sticky = True` means "this view's design supports re-registering on
a new parent — background tasks and DOM subtree are safe to carry
across"). The `sticky_id` decides *which slot* to re-attach to.

### Why the class must opt in

Not every LiveView is safe to make sticky. Views that hold references
to the old request / resolver_match / parent's channel group will
misbehave when the parent changes mid-session. Making opt-in explicit
ensures the class author has thought about the contract.

## The `{% live_render 'path' sticky=True %}` tag

Same dotted-path resolution as Phase A's non-sticky `live_render`:

```django
{% live_render "myapp.views.AudioPlayerView" sticky=True %}
{% live_render "myapp.views.NotificationCenter" sticky=True notifications_channel="global" %}
```

The tag:

1. Resolves the dotted path via `django.utils.module_loading.import_string`.
2. Validates against `settings.DJUST_LIVE_RENDER_ALLOWED_MODULES` (if set).
3. Asserts the resolved class has `sticky = True` (else `TemplateSyntaxError`).
4. Mounts the child, captures its rendered HTML.
5. Wraps the HTML in a `<div dj-view dj-sticky-view="<id>" dj-sticky-root ...>`.
6. Stamps `data-djust-embedded` onto every dj-event-bearing tag inside.

Any `kwargs` after `sticky=True` pass through to the child's `mount()`.

### Changed kwargs: the `_on_sticky_update` hook

A sticky child keeps its live instance across parent re-renders, so its
`mount()` runs once and the tag's kwargs reach it once. When the parent renders
the tag again with different values (`{% live_render "..." sticky=True
section=section %}` after `section` changed), a child that defines
`_on_sticky_update(self, changed)` and names the input in
`sticky_update_inputs` receives them:

```python
from djust import LiveView, state


class Sidebar(LiveView):
    sticky = True
    sticky_id = "sidebar"
    sticky_update_inputs = ("section",)
    section = state("home")
    collapsed = state(False)

    def mount(self, request, section="home", **kwargs):
        self.section = section

    def _on_sticky_update(self, changed):
        if "section" in changed:
            self.section = changed["section"]
```

`section` is declared with `state()`, so it renders by itself: under explicit
exposure (the default) a value set on `self` without `state()` never reaches
the template.

How it behaves:

- **When.** On the parent render that sees a different value, after the child's
  authorization is re-checked and before the child renders, so that same render
  already shows the new input.
- **What it gets.** `changed` is a dict of the kwargs that are new or whose value
  differs from the ones the child was last given, mapped to their **new** values.
  Unchanged kwargs are absent; the old values are whatever the child holds in its
  own state. A kwarg dropped from the tag is not reported.
- **No remount, no reset.** `mount()` does not run again and the child keeps its
  state (here, `collapsed`). The hook decides what to change.
- **Once per change.** The new values are recorded after the hook returns, so it
  does not run again until they change again. Values that compare by identity
  (a `QuerySet`) look changed on every render, so keep the hook idempotent.
- **Synchronous and cheap.** It runs while the parent renders. An `async def`
  hook is refused with a `TypeError`.
- **A failing hook fails the parent.** An exception propagates out of the tag, as
  one from `mount()` would, and the new values are not recorded as applied. So the
  parent keeps failing to render (every event on it) until the tag passes a value
  the hook accepts, when the hook runs again and succeeds. Validate, and handle the
  values you can recover from, inside the hook.
- **Values are raw.** `changed` holds what the template engine handed the tag,
  exactly as `mount()` kwargs are: scalars keep their type, but a list or other
  non-scalar arrives as the string the template would print (`'[1, 2]'`). Treat
  them as untrusted input (for example `q=request.GET.q`) and validate and convert
  them in the hook as you would in `mount()`.
- **Optional.** A child that does not define it behaves as before: the new values
  are ignored and djust logs one warning naming the changed kwargs.
- **Not a client event.** The leading underscore keeps it out of event dispatch;
  only the tag calls it. Do not decorate it with
  `@event_handler`.
- **Updatable vs identity inputs.** Under explicit exposure only the names in
  `sticky_update_inputs` (a tuple of input names; anything else is refused with
  a `TemplateSyntaxError`) reach the hook. Every other input is part of the
  child's identity: a change to one remounts the child and discards its
  in-memory state. Its `persist="server"` fields survive a change to an
  updatable input, but not to an identity input. The object permission is
  checked again after the hook runs, so an updatable input that names the
  object cannot switch the child to one the user may not see. On the HTTP
  fallback (and on any mount that restores saved state) the child is mounted
  afresh, its saved fields are restored, and the hook then receives every
  updatable input on the tag, so it ends where a live socket's child would.
  Setting `sticky_update_inputs` on a non-sticky or legacy view warns: it is
  ignored there.
- **Preserved children.** An explicit sticky carried across a `live_redirect`
  gets the hook with the destination's changed updatable inputs, and is
  re-rendered to the browser right after the mount frame. A legacy sticky
  preserved across a `live_redirect` is not rendered again (the browser keeps
  its DOM), so the hook does not run and a changed kwarg logs the warning.

### Allowlist mismatch

If `DJUST_LIVE_RENDER_ALLOWED_MODULES` is set (a list or tuple of
module prefixes) and the dotted path doesn't match any prefix, the
tag raises `TemplateSyntaxError` — same as non-sticky `live_render`.

## V012 system check

<a id="v012-system-check"></a>

djust ships a `manage.py check` warning, **`djust.V012`**, that catches the
most common sticky-child footgun: a sticky-child view (`sticky = True`) whose
own template root declares its own `dj-view` attribute.

The wrapper that `{% live_render ... sticky=True %}` emits already carries
`dj-view`. A sticky child that *also* puts `dj-view` on its root produces a
nested, duplicate `dj-view` inside the wrapper — the child's client-side mount
breaks and its events silently don't bind. (A normal page view's root, by
contrast, carries `dj-view` — stamped automatically on `<div dj-root>`, or
written explicitly — which is exactly why this mistake is so easy to make.)

```
$ python manage.py check
?: (djust.V012) myapp.views.AudioPlayerView: sticky child template declares
   its own 'dj-view' on its root — this nests a duplicate dj-view inside the
   sticky wrapper and breaks the child's client-side mount (its events won't
   bind).
   HINT: ... Remove the dj-view attribute from this sticky child's root element.
```

**Fix:** remove `dj-view` from the sticky child's root element — the
`{% live_render ... sticky=True %}` wrapper provides it.

The check only inspects views with `sticky = True`, so it never false-positives
on normal page views. A `dj-view` that appears only inside a `{% comment %}`
block (e.g. documenting the wrapper) is ignored. To opt out entirely, add
`DJUST_CONFIG = {'suppress_checks': ['V012']}` to your settings.

## `[dj-sticky-slot]` markers

Destination layouts declare re-attachment points with
`<div dj-sticky-slot="<id>">`. The element can be empty (the client
replaces it) or contain fallback content for the pre-JS render.

```django
<div dj-sticky-slot="audio-player"></div>
<div dj-sticky-slot="notification-center"></div>
```

### What happens when a slot is missing

If the destination layout does NOT contain
`<div dj-sticky-slot="audio-player">`, the server's post-render slot
scan in `_mount_page` drops the sticky from its survivor list. The
client's `reattachStickyAfterMount` also defends against drift: any
stashed subtree with no matching slot fires
`djust:sticky-unmounted` with `reason='no-slot'` and is dropped.

This is the canonical "sticky leaves the app shell" path — a
`ReportsView` that doesn't embed the audio player at all means the
user sees the audio player die when they navigate there. Design
your layouts to declare slots for every sticky you want preserved.

## Lifecycle events

The sticky subtree dispatches CustomEvents you can listen to:

| Event | When | `detail` |
|---|---|---|
| `djust:sticky-preserved` | Successful reattach at a slot in the new layout | `{sticky_id}` |
| `djust:sticky-unmounted` | Sticky was discarded | `{sticky_id, reason}` where `reason` is `'server-unmount'` or `'no-slot'` (an auth denial arrives as `'server-unmount'`) |

Events dispatch on the sticky subtree element. Since CustomEvents
bubble, `document.addEventListener('djust:sticky-preserved', ...)`
catches them after the reattach lands the subtree in the new DOM.

### Example listener

```html
<script>
document.addEventListener('djust:sticky-preserved', (e) => {
    console.log('Sticky', e.detail.sticky_id, 'survived navigation');
    // Re-initialize anything that needs the subtree to be in
    // the live DOM (e.g. a chart library that probes its container).
});
document.addEventListener('djust:sticky-unmounted', (e) => {
    // Auth-recheck denials surface as 'server-unmount'.
    if (e.detail.reason === 'server-unmount') {
        console.log('Sticky', e.detail.sticky_id, 'unmounted by the server');
    }
});
</script>
```

## Auth re-check semantics

Every `live_redirect` re-runs authentication against the destination
URL via `djust.auth.check_view_auth_lightweight(child, new_request)`
for every staged sticky. The helper:

* Runs the sticky's `check_permissions(request)` if defined.
* Checks `permission_required` via Django's permission system.
* Validates `login_required` against `new_request.user`.
* Returns `True` for allow, `False` for deny.

A `False` return unmounts the sticky: `_on_sticky_unmount()` is called
on the instance, the
child is dropped from the survivor set, and the client receives a
`djust:sticky-unmounted` event with `reason='server-unmount'` once
`sticky_hold` arrives.

The default `_on_sticky_unmount()` calls `self.cancel_async_all()`, which
drops the child's scheduled `start_async` tasks and skips the re-render of
the ones already running. If you override it to release other resources,
call `super()._on_sticky_unmount()` too. (Before 1.2.1 the method it called
did not exist, so nothing was cancelled; #2969.)

### Why lightweight?

The full `check_view_auth` path raises `PermissionDenied` or a redirect
response on deny. Sticky staging is a best-effort background check —
we want a boolean outcome so the consumer can fall through to mount
the new view regardless. `check_view_auth_lightweight` does the same
checks and returns `bool`.

### What `PermissionDenied` in `check_permissions` looks like

If your sticky's `check_permissions(request)` raises `PermissionDenied`
(or returns `False`), the sticky unmounts. Think of this as: *"the
user just clicked into an area where this widget shouldn't show its
state."* A notification center that reveals cross-tenant data should
deny on `request.user.tenant != self.tenant` — the re-check catches
any retained-after-logout edge cases.

## Common patterns

### Pattern 1: App-shell with global sticky widgets

```django
{# myapp/templates/myapp/shell.html — shared layout extends #}
{% extends "base.html" %}
{% load live_tags %}
{% block body %}
    <div dj-root>
        <aside>... sidebar content ...</aside>
        <main>
            {% block page %}{% endblock %}
        </main>
        {% live_render "myapp.views.AudioPlayerView" sticky=True %}
        {% live_render "myapp.views.NotificationCenterView" sticky=True %}
    </div>
{% endblock %}
```

The root must be a literal `<div dj-root>`: that is the tag the server
stamps `dj-view` onto, so a `<main dj-root>` root isn't mountable. Every
page that extends the shell embeds the stickies. On the first render they
mount fresh; after a `live_redirect`, `{% live_render %}` finds the
preserved instance and emits only a slot, so the survivor is re-attached
without running `mount()` again.

### Pattern 2: Wizard with sticky preview pane

```django
{# Each step of a 3-step wizard shows the same live preview. #}
<div dj-root>
    <h1>Step {{ step }}/3</h1>
    <form>...</form>

    <aside>
        <h2>Preview</h2>
        {% if step == 1 %}
            {% live_render "myapp.wizard.PreviewPane" sticky=True product=product %}
        {% else %}
            <div dj-sticky-slot="wizard-preview"></div>
        {% endif %}
    </aside>
</div>
```

The preview is first embedded on step 1 (which defines it). Steps 2
and 3 declare only the slot, and the sticky survives with the user's
last state as they navigate forward/back.

## Limitations

1. **No survival across WS reconnect by default**. When the WS closes
   (tab backgrounded long enough for idle timeout, network blip, server
   restart), the sticky dies on the server side and the client's
   stash is cleared. Re-mount happens from scratch on reconnect.
   A sticky child under explicit exposure gets its declared
   `state(..., persist="server")` fields back; see
   [Sticky-Child State Persistence](sticky-child-persistence.md).
2. **No cross-tab sync**. Two tabs of the same app don't share a
   sticky instance. Each tab has its own WS and its own sticky.
3. **`<head>` merging is not implemented**. If your sticky needs a
   specific stylesheet or font, include it in the initial layout's
   `<head>` — subsequent ``live_redirect``s don't swap the `<head>`,
   so this is a one-time decision.
4. **Sticky classes must be importable by dotted path**. The
   `{% live_render %}` tag uses `django.utils.module_loading.import_string`.
   Module-level classes only — no inner classes.
5. **Rendering errors on the sticky unmount it**. If the sticky's
   re-render raises during a `sticky_update`, the exception bubbles
   and the next navigation will unmount it. Keep sticky render paths
   defensive.

## Debugging

### Enable verbose logs

```javascript
globalThis.djustDebug = true;
```

This enables stash operation logs — every `stashStickySubtrees`,
`reconcileStickyHold`, `reattachStickyAfterMount`, `clearStash`
call logs what it did. Useful for "why did my sticky unmount?"
questions.

### Inspect DOM attributes

In the browser devtools:

* `[dj-sticky-view="<id>"]` — the outer wrapper of a sticky that's
  currently live.
* `[dj-sticky-slot="<id>"]` — a declared re-attachment point in a
  layout (replaced by the subtree on reattach, so only visible when
  the sticky has unmounted or is between stashes).
* `[dj-sticky-root]` — defensive attribute that marks "not a
  page-root view" to client code that walks `[dj-view]`.

### Inspect the stash

In dev:

```javascript
console.log(djust.stickyPreserve._stash);  // Map<string, Element>
```

The `_stash` underscore prefix signals "dev only — do not rely in
production code". Use the lifecycle events instead.

## FAQ

**Q: Can I change `sticky_id` dynamically?**

No. `sticky_id` is a static identity — the server uses it to key
the staging dict, the client uses it to key the stash and match
slots. Changing it mid-session would orphan the pre-change subtree.

**Q: Does `start_async` survive?**

Yes. The task handle lives on the child instance (Python object
identity is preserved across the live_redirect). `start_async`
tasks keep executing on the same background threadpool against the
same view instance. Same for `@background`-decorated handlers.

**Q: What if two pages declare different `sticky_id`s for the same view class?**

They can't: `sticky_id` is a class attribute with no default, so one
view class has exactly one `sticky_id`, and `{% live_render ...
sticky=True %}` raises `TemplateSyntaxError` if it is unset. Within one
page, two sticky embeds with the same `sticky_id` also raise
`TemplateSyntaxError`. To get separate sticky instances, use separate
subclasses, each with its own `sticky_id`.

**Q: Can I call `self.live_redirect()` from a sticky?**

Yes. Inbound events to the sticky route through the parent's
registry by `view_id`. The sticky's `live_redirect` triggers the
parent's navigation, which runs the preservation cycle — the
sticky preserves itself across its own redirect.

**Q: How do I force-unmount a sticky?**

Call `self.cancel_async(name)` for each task you started, then
`self.live_redirect(...)` to a page that omits the slot. The server's post-render scan will
drop the sticky and emit `djust:sticky-unmounted reason='no-slot'`.
