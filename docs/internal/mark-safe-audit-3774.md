# Audit of the `mark_safe` sites the taint guard flags outside `djust.theming` (#3774)

`scripts/lib/safe_markup_taint.py` (the guard of #3766) flagged **125** `mark_safe` / `SafeString` /
`SafeText` call sites in `python/djust` (tests and `djust/theming` excluded) as markup built from a
value it cannot show is escaped. This is the record of reading every one of them, not of counting
them. #3820 then made the two wrappers around `mark_safe` visible to the guard (`_safe`, `safe_html`:
103 more sinks) and taught it the cases that made most of the 125 need a person; what is left is the
baseline below. Section "#3820" has the numbers and what each lesson was worth.

## Result

| verdict | meaning | count |
|---|---|---|
| **S** | safe: every raw-looking value is a constant, escaped, coerced or validated (evidence cited) | #3774: **125** sites, 96 sinks in 93 functions audited, 29 re-sourced (below). #3820: **199** sinks once the wrappers count; the guard proves 144 of them itself and **55 sinks in 51 functions** were still audited by hand (40 sinks in 37 of the original functions, 15 sinks in 14 functions the wrappers and the review of #3848 added); by the follow-ups of #3845 / #3846 / #3847 the table below is **39 sinks in 36 functions** (it is generated, so its count is the count) |
| **U** | a raw value reaches the markup unescaped | **0** in the flagged sinks; one CLASS found one call below them and fixed: attribute NAMES (below). #3820 read 15 more sinks and found none; it makes no claim about the 144 the guard proves, beyond what the guard and the sweep show |
| **N** | needs a decision | **3** items, filed as #3818, #3819 (two items), all since decided and fixed (below); one adjacent finding filed as #3824, also fixed |

The sinks were flagged because the guard was name-based and single-function: it did not follow a value
across a call into a helper that escapes it, treated a name that is reassigned (`width = int(width)`) as
still raw, and did not know the project's own escapers. #3820 taught it those, so this list could shrink:
from 199 flagged sinks to 55. A flag is not a vulnerability and a clean verdict is not a proof: the guard has
known false negatives (see "What the guard still does not see").

## How each site was read

For every flagged function the raw-looking interpolations were listed (a script over the guard's own
scopes, so it uses the same notion of "raw"), each was traced to where its value comes from, and the
function and the helpers it calls were read. The rule for **S**: the value is (a) a constant, (b)
`conditional_escape` / `escape` / `html.escape` / `format_html` output, (c) coerced with `int()` /
`float()` with a numeric fallback, (d) checked against a constant set or a regex before it is used,
(e) the output of a helper that does one of those internally (`safe_url`, `url_attr`,
`safe_css_color`, `safe_css_length`, `rich_html`, `upload_attrs`, `voice_extras`,
`map_picker_attrs`, `pad_extras`, `interpolate_color`, `field_aria_attrs`; each one read), or (f) the
rendered body of the tag (`nodelist.render(context)`, or the Rust block handler's rendered children,
which `crates/djust_templates/src/renderer.rs` produces with the engine's autoescape).

Two helpers keep a trailing newline: `safe_css_length("10px\n")` and `safe_css_color("red\n")` return
their input unstripped. Neither can carry a quote, `<` or `;`, so inside an attribute or a
`<style>` value the newline is whitespace; noted, not changed.

## The baseline is machine-checked

`scripts/lib/safe_markup_audit.py` holds one entry per `(file, function)`: the number of flagged
sinks, the reason, and **evidence**: `(file, literal)` pairs, each of which must appear in LIVE CODE
of its scope: comments, docstrings, a string dropped into a body, an `if False:` / `while 0:` branch
(or the `else` of `if True:`), statements after a `return` / `raise` / `break` / `continue`, and a
nested `def` with no decorator that nothing in its function reads do not count (#3827). That is
decided on the AST (`_dead_statements`) and stops there: a branch that is referenced but never runs
at runtime (`if flag():` with a flag that is always false), a callback that is registered and never
fired, and a `lambda` are still counted, and a runtime fact is the payload sweep's to catch. The
scope defaults to the audited function
itself when the literal is in the audited function's file, so a twin of the escape elsewhere in the
file does not satisfy it (the first version checked the whole file, and `slider`'s
`e_name = conditional_escape(name)` occurs in several functions); a helper's literal names its own
scope as a third element. Every entry needs at least one literal in its own body.

`python/tests/test_safe_markup_audit_3774.py` fails on a flagged site with no entry, on a function
that gained a sink (the older theming allowlist, keyed by function only, would have waved it
through), on an entry with no site or a different count, on an entry without a reason or evidence,
on evidence that is not live code in its scope, and on an entry with no literal in its own body. The
table below is generated from the same data (`python scripts/lib/safe_markup_audit.py --table`); the
test compares it, without line numbers, to the table in this file.

## The payload sweep, and what it does and does not reach

`python/tests/payload_sweep_3774.py` and `payload_drivers_3774.py` drive the audited sinks with a
hostile value and PARSE the output (an event-handler attribute, an element the payload opened, a
`style` carrying the payload, or a navigation attribute whose value starts with `javascript:` /
`vbscript:` / `data:text/html` fails). Two payload modes: `markup`
(`ZQ"onmouseover=ZQ<b id=ZQ>'ZQ</script></textarea></title><svg onload=ZQ>` in every argument) and `url` (the same, but an argument that looks like a URL gets
`javascript:ZQ(1)`: escaping alone does not stop that, only `safe_url` / `url_attr` do). Each
argument takes the shape the code coerces it from: a keyword the tags `int()` is a number, a
parameter whose default is a number is a number, a list parameter gets dicts carrying the payload
under every key the tags read (with a second row whose flags are false, because a flag holding the
payload is truthy and switches off the very branch under test), a flag is run both ways.

The first version of this sweep said it covered every audited sink and reached 74 of the 96:
`int(PAYLOAD)` raises, or the tag never got a valid data shape. Now **`TestEverySinkIsReached` takes
line coverage over the sweep and fails when an audited sink's lines never executed**, unless the
entry carries an `unreached` reason (and fails if such an entry IS reached). Sinks not reached
today: 0.

Thirteen gate-offs, each removing one escape or validation inside an AUDITED sink, all fail the sweep:
`slider` name, `number_stepper` name and label, `PivotTable` column header, `breadcrumb` `safe_url` ->
`conditional_escape` (the URL mode), `live_render` id, `render_modal` title, `FormMixin.as_live`
help text, `model_table` cell, `ColocatedHook` nonce, `_client_config_html` path, `live_input`
option label, `djust_sw_register` scope and `djust_skeleton`'s size regex (the `style` check). The
baseline alone cannot be relied on for this: it judges a function by its sink COUNT, so swapping an
escaped value for a raw one inside an audited function leaves the guard exactly as flagged as
before, and it notices only if the removed line happens to be one of the pinned evidence literals.
The sweep does not depend on someone having pinned that line.

The payload carries `</textarea></title>` ahead of its `<svg onload=ZQ>` (#3827). The contents of
`<textarea>` and `<title>` are RCDATA: the parser never turns text inside them into elements, so a
payload that is interpolated raw INTO one stayed inert text and the sweep reported it clean, while a
browser ends the element at the first `</textarea>` / `</title>` it finds in that text. Four gate-offs
passed the sweep without the closers and fail it with them: `build_tag` printing a `<textarea>`
body raw, `PromptEditor`'s `{tmpl}</textarea>`, `dj_textarea`'s `{value}</textarea>` and the Gantt
bar's SVG `<title>{name}`. The unmutated tree stays at zero findings.

Since #3820 the sweep also drives the **Rust-native handlers** (`rust_handlers.py`): every handler the
module registers is called as the engine calls it, `handler.render(args, [content,] context)`, with the
operands `key=__v_key` resolved from the context and the block body a `SafeString` (the engine's
contract, #2379), in every payload shape and both modes, and once more with every flag key false (a
flag holding the payload is truthy, and `DataTableHandler` returns its loading skeleton before it
builds the table). Their output is parsed like the Django tags'. So the handlers the guard now
proves, the 14 it still flags and the dev-tools nodes are all rendered under the payload.

What the sweep does not do: `ColocatedHookNode` is not given a hostile NAME (see its row). Since #3818 / #3819 the
`live_input` driver also passes an `on*` attribute and URL-valued attributes holding the payload
(they must be refused or neutralised), and `live_render` is given a plain-`str` placeholder holding the
payload (it must come out escaped).

## #3820: the wrapper sinks, and what the guard learned

**The sinks it could not see.** The guard matched `mark_safe`, `SafeString` and `SafeText` (and the
format string of `format_html`) by name. `_safe(...)` (187 call sites in `components/rust_handlers.py`)
and `djust._html.safe_html(...)` are `cast(str, mark_safe(html))`, so a new `def _zz(v): return
safe_html(f"<div>{v}</div>")` passed the guard, this baseline and the sweep. Both are sinks now
(`WRAPPER_SINKS`), and a test fails when another function whose body is one call of a sink on its own
parameter is not named a sink, so the next wrapper cannot be invisible. With them the first guard
flagged **199** sinks (96 audited in #3774 plus 103: 98 in `rust_handlers.py`, 5 in `_dev_tools.py`).

**What it learned**, and what each lesson was worth on this tree (sinks that come back when ONLY that
lesson is switched off, over the final 54; the lessons overlap, so the rows do not add up):

| lesson | sinks it clears |
|---|---|
| flow: only the bindings that REACH a use count (`width = int(width)`), over `if` / `for` / `while` / `try` / `with` / `match` | 53 |
| the project's escapers, trusted by the module that defines them (`safe_url`, `url_attr`, `srcset_attr`, `safe_css_*`), in the position they are clean in, and relative imports resolved to that origin | 41 |
| the block `content` of a Rust handler's `render(self, args, content, context)`: the engine hands it over as a `SafeString` | 41 |
| a call to a helper this file defines, judged by what it returns | 21 |
| a class table (`self.ICONS.get(k, "")`) and class constants | 17 |
| record builders (`upload_attrs`, `pad_extras`, `clamp_cells`, `rich_html`, `render_markdown`, ...) and their fields | 15 |
| narrowing: `x in CONSTANT`, `x == "a"`, `isinstance(x, int)` on the branch where they hold | 12 |
| an imported string constant (`ITEMS_HTML`) | 2 |
| `safe_css_*` clean when their `default` is, `sum` of clean values | 0 on this tree (pinned by tests) |

Everything it learned errs towards NOT clearing: a coercion in one branch, past a `continue` / `break`,
in a loop that comes back round, in a `try` body whose handler runs, in a `with` that can swallow an
exception, after a `+=` / `append`, in a closure, under `global` / `nonlocal` / `:=` / `finally`,
beside an `import` or `match` capture of the same name, or in a function that calls `locals()` keeps
the name raw (the cases are in `test_safe_markup_guard_3820.py`). `assert` narrows nothing, because
`python -O` removes it.

**The lesson that was a bug.** While teaching it class tables: `TABLE.get(key, default)` was judged by
the table alone, so a raw `default` came out clean. No site in the tree used it. It is flagged now.

**Re-exports.** `safe_url` (three tag modules), `conditional_escape` (`_dev_tools.py`) and
`escape_json_for_script` (three call sites) were imported through a re-export, which the guard does not
trust; they import from the defining module. `TestNoEscaperIsImportedThroughAReExport` finds the class
without running the guard.

**What the analysis is checked against.** `python/tests/flow_fuzz_3820.py` generates random functions,
RUNS them with a marker as the raw value and fails when a `mark_safe` that received the marker was
not flagged: 0 false negatives in 40 000 programs across 16 seeds, and 57 unsafe functions from an independent review's corpus are RUN (each must emit the payload raw) and flagged. Twenty-two deliberately broken analyses (a loop that
forgets its `break` or `continue` states, an `if` that follows one branch, a merge that keeps the first
path, narrowing on the wrong edge, an `assert` that narrows, an exception that sees only the state
before the `try`, a helper that is always clean, a mutated collection still taken as constant, `.get`
ignoring its default, ...) are each caught by the fuzz or a directed row.

**What the guard still does not prove**, and why 14 functions are audited by hand (13 below and `JSChain.__html__`, which sits behind a `__getattr__`): a helper method
whose parameter the caller escaped (`_render_tree_node`'s `depth`, `_render_node`'s `e_event`,
`FeedbackWidgetHandler`'s `e_event`), a nested function called with literal arguments (`_dbtn`), a
value the standard library makes digits (`date.isoformat()`, `calendar.monthdayscalendar`), and a
`str(x) in TABLE` test (narrowing reads `x`, not `str(x)`). Each needs a rule with its own proof
obligation (all callers visible; a type fact), which is a different change.

**Since then** (#3845, #3846, #3847) the nested function, the standard-library facts and the `str(x) in
TABLE` test are rules of the guard. The helper methods are not a rule: a method can be called by a
subclass in any file, so the guard still judges a method's parameters raw. `OrgChartNode._render_node`
and `FeedbackWidgetNode._render_thumbs` / `_render_stars` / `_render_emoji` now take the event as it is
and escape it where they write it, `FileTreeNode._render_tree_node` writes `int(depth)`, and
`ProgressHandler` reads `int(...)` of the Python tag's clamped value, so the guard proves all four and
their entries are gone. `_root_layout_html` (the core layout renderer: slices of the engine-rendered
body) and `DataTableHandler.render_kwargs` (the row URL helper) stay audited.

**The review of the first version of this change** (#3848) found that it trusted too much, and 27 of what it
found had been flagged by the first guard and were not any more. What changed, each pinned by the corpus the
reviewer wrote (run, not read):

* a class attribute read through `self.X` is a constant only if nothing writes it: not under `setattr`,
  `__dict__`, `__setattr__`, `vars`, `globals()` anywhere in the file, not in a class that inherits (anywhere in
  the package) from one that writes its constructor keywords with `setattr` (`Component` does, for every
  keyword of `__init__` and `update()`), not when changed through `self` / `cls` / an alias, not when a
  class of the same file overrides it, not for a dataclass-style field;
* a collection a membership test narrows against, and a module or class table read from a function, is a
  constant only if nothing in the file changes it in place (any mutating method, `D[k] = v`, `|=`), declares
  it `global`, or hands it on (`a = D`, `f(D)`, `return D`); a LOCAL list is judged by its own function;
* a helper is a helper only if nothing rebinds it (`global`, `globals()`, `setattr`) and a bare name in a
  method is the module's, not the class body's (Python's own scoping);
* equality narrows only against a literal; an import the file rebinds is not the import; a function whose
  every returned value is a sink applied to a parameter (through `str`, `.strip()`, `cast`, `*args`, a
  lambda, a `partial`) is a wrapper and a sink, found by data flow;
* the depth bound flags instead of clearing; a `global` / `nonlocal` write from another scope is a raw
  binding; the handlers of an `except*` run one after another;
* `attr_name` is a legal NAME, and `onmouseover` is legal, so it is not cleared; `escape_json_for_script`
  leaves `"` alone, so it is clean only for `json.dumps` output in script TEXT; a `safe_url` / `safe_css_*`
  value is clean in text or a quoted attribute, not in `href={...}`; a `*args` / `**kw` may hide the
  default;
* `str.replace` with a raw argument, `re.sub`, `str * n`, `a.__add__(b)`, `d.update(k=raw)`,
  `d.setdefault(k, raw)`, `d |= {...}`, `items += more` and more ways to alias a sink are judged.

**What the guard still does not see**, probed by the review and listed in one issue: a dict KEY built from
raw data and then iterated, a closure that appends to the enclosing function's list, `format_html_join`'s
format string, an `await` or `*args` as the sink argument, `@html_safe` / `__html__` and a `SafeString`
subclass, a sink in a default argument or a decorator, `str.translate`, a module-level or class-body loop,
Python 3.14 t-strings. Its docstring says so.

## U (fixed): an attribute NAME was written unescaped

`djust._html.build_tag` is documented as the one place every value is escaped. A **value** was; a
**name** was interpolated raw. `{% live_input ... event=var %}` takes `event` from a template
argument and uses it as the attribute name, so a name can come from data:

```
live_input("text", handler="h", event="dj-input onfocus=alert(1) autofocus y")
before: <input type="text" ... name="h" dj-input onfocus=alert(1) autofocus y="h" />
after:  ValueError: 'dj-input onfocus=alert(1) autofocus y' is not a valid HTML attribute name
```

Escaping cannot repair a name (the payload has nothing to escape), so `djust._html.attr_name` checks
it against the HTML spec's rule (no whitespace, controls, quotes, `<`, `>`, `/` or `=`). Every real
name (`dj-input`, `aria-label`, `@click`, `:class`, `dj-keydown.enter`) passes byte-identically.
`FormMixin.as_live`'s `BaseAdapter._build_tag` uses the same check.

The review of the first version found the same class in the writers that do not go through
`build_tag`; none is reachable from template data today (a name is a keyword or a dict key the
developer wrote), which makes them the parallel-path twin rather than a new hole, and each now calls
`attr_name`: `render_icon`'s extra attributes (it `html.escape`d the NAME, which cannot make one
safe), `Button` and `Card` `data-*` keys, `PaginationComponent._click`'s `data-*` keys, and
`LiveComponent.event_attrs`'s trigger and `dj-value-*` keys. `components/ui/dropdown.py` already
guarded its `data-*` keys with `_DATA_KEY_RE`. Tests: `python/tests/test_attr_name_injection_3774.py`,
each fix gate-offed on its own.

## N: decided and fixed

* **#3818** — `live_input` passthrough attributes had no URL-scheme / `on*` / `type`-override policy
  (`formaction="javascript:..."` rendered as given; theming's `_passthrough_attrs` rejected it). Decided:
  one policy in `djust._attr_policy.passthrough_attrs`, used by every passthrough writer (`live_input`,
  `FormMixin.as_live` widget attrs, `render_icon` extras, and with it the native `{% icon %}` handler):
  an `on*` NAME (and `@`, `x-on`, `v-on`, `hx-on`) raises `ValueError`; a URL VALUE the shared allowlist
  rejects renders `#` in every URL attribute (`href` / `src` / `action` / `formaction`, `poster`, `srcset`,
  `ping`, `data`, `background`, `xlink:href`, `dj-navigate` ...) and never raises, because a value can come
  from data and an error page it triggers for every viewer is its own hole; a `type` VALUE of `image` /
  `submit` / `reset` / `button` is left out; everything else unchanged.
  `python/tests/test_passthrough_attr_policy_3818.py` pins it on both engines and against theming's
  own implementation.
* **#3819** — two raw-markup slots with no escaping contract. Decided: `live_render`'s
  `lazy={"placeholder": ...}` follows Django's rule (`conditional_escape`): a marked-safe value is markup,
  a plain `str` is text. `routing.get_route_map_script` (and the two other developer-config JSON blobs
  inlined in a `<script>`: the handler-metadata script and `DJUST_LOADING_GROUPING_CLASSES`) now pass
  their JSON through `djust.security.json_script.escape_json_for_script`.
  `python/tests/test_raw_slots_3819.py`.
* **#3824** (adjacent, found by the writer grep) — `template_tags/pwa.py` wrote resolved tag
  arguments into Django template SOURCE, so a context value reaching `{% djust_pwa_head name=var %}`
  could end the tag and print markup. Fixed in #3828.

## Re-sourced: flagged only because the escaper was imported through a re-export

`_advanced.py`, `_charts.py` and `_forms.py` imported `conditional_escape` from `._registry`, which
re-exports `django.utils.html.conditional_escape`. The guard trusts an escaper by its **origin**, never
its spelling (`from re import escape` must not count), so every site those modules escaped was flagged.
Importing it from `django.utils.html` makes the origin visible, and 29 of the 125 sinks
stop being flagged without any behaviour change. Each is clean under the guard's full rules, and the
payload sweep renders them.

* `components/templatetags/_advanced.py`: `TourNode.render`, `GanttChartNode.render (2 sites)`, `DiffViewerNode.render (2 sites)`, `PivotTableNode.render`, `OrgChartNode.render`, `ComparisonTableNode.render`, `MasonryGridNode.render`, `CursorsOverlayNode.render`, `LiveIndicatorNode.render`, `CollabSelectionNode.render`, `ReactionsNode.render`, `CronInputNode.render`
* `components/templatetags/_charts.py`: `BarChartNode.render`, `LineChartNode.render`, `PieChartNode.render (2 sites)`, `SparklineNode.render`, `HeatmapNode.render (2 sites)`, `TreemapNode.render`
* `components/templatetags/_forms.py`: `search_input`, `password_input`, `autocomplete`, `dependent_select`, `currency_input`, `form_errors`, `field_error`

## The audited baseline

Verdict **S** for every row. Paths are relative to `python/djust/`. Every row is a function the
guard still cannot prove; #3845 (a nested function bound from its call sites), #3846 (`str(x) in
TABLE`) and #3847 (calendar and date facts, `staticmethod` of an imported helper) proved ten more and
took them off. Line numbers are those of the
branch this file was generated on; regenerate with `python scripts/lib/safe_markup_audit.py --table`.
Every cited line is resolved by the script against the files, not typed; an evidence line is the
first match inside its scope.

| file:line (the def) | function | sinks | verdict | why it is safe | evidence (file:line) |
|---|---|---|---|---|---|
<!-- audit-table:begin -->
| `components/base.py:391` | `Component.asset_tags` | 1 | S | joins djust.assets.tags.asset_tags() results, which are format_html SafeStrings | `components/base.py:397`<br>`assets/tags.py:227` |
| `components/icons.py:174` | `render_icon` | 1 | S | class names are the constant size label plus html.escape(custom_class); every extra attribute VALUE is html.escape'd and every extra attribute NAME is checked by attr_name (before #3774 the name was only html.escape'd, which cannot make a name safe: `x onfocus=alert(1) y` rendered a live handler; fixed, python/tests/test_attr_name_injection_3774.py); since #3818 the extra attributes first pass djust._attr_policy.passthrough_attrs (an on* name is refused with ValueError, a URL the allowlist rejects renders `#`); px is int(); svg_inner is the bundled / DJUST_COMPONENTS_ICON_SETS (developer settings) markup keyed by name, never the caller's text | `components/icons.py:215`<br>`components/icons.py:225`<br>`components/icons.py:224`<br>`components/icons.py:221`<br>`components/icons.py:207`<br>`components/icons.py:199` |
| `islands.py:405` | `BoundIsland._render_template` | 1 | S | the output of the template engine, which autoescapes every value of the method's dict: a whole file goes through the component file renderer (harden_context), a named part of a file is included by a name json.dumps quotes and the @island declaration (developer code) supplies **Not reached by the payload sweep:** the sweep draws components and template tags; an island is a method of a LiveView, escaped markup is asserted in python/djust/tests/test_islands.py | `islands.py:419`<br>`islands.py:415`<br>`islands.py:416` |
| `forms.py:1053` | `FormMixin.as_live` | 1 | S | joins adapter.render_field() output; BaseAdapter escapes wrapper/label/help text/errors/choices/values and (since #3774) checks attribute names in _build_tag; since #3818 the widget attrs it merges pass djust._attr_policy.passthrough_attrs (an inline event handler name is refused with ValueError, a rejected URL renders `#`, a submitting `type` is left out); a custom adapter owes the same (FrameworkAdapter contract) | `forms.py:1094`<br>`frameworks.py:214`<br>`frameworks.py:419`<br>`frameworks.py:330`<br>`frameworks.py:351` |
| `template_tags/lorem.py:42` | `LoremTagHandler.render` | 1 | S | wraps the paragraphs of django.utils.lorem_ipsum (a fixed corpus) in <p>; same as Django's own lorem tag | `template_tags/lorem.py:64`<br>`template_tags/lorem.py:26` |
| `templatetags/djust_pwa.py:192` | `djust_sw_register` | 1 | S | nonce_attr is escape()'d in _nonce_attr; the URL and scope are _script_json(): json.dumps with < > & and U+2028/9 escaped, so neither can end the script element | `templatetags/djust_pwa.py:218`<br>`templatetags/djust_pwa.py:92`<br>`templatetags/djust_pwa.py:102` |
| `templatetags/live_tags.py:290` | `_client_config_html` | 1 | S | the three meta prefixes are escape()'d; the route-map script is routing.get_route_map_script (format_html around json.dumps of developer URL config, which since #3819 is passed through escape_json_for_script so `<`, `>` and `&` cannot end the script whatever the config holds) | `templatetags/live_tags.py:315`<br>`routing.py:502`<br>`routing.py:573` |
| `templatetags/live_tags.py:885` | `live_input` | 1 | S | html is build_tag output: every attribute VALUE is escape()'d, select options escape()'d, textarea content escaped; attribute NAMES (event=, passthrough keys) were not checked until #3774 (the audit's one U, fixed in djust._html.attr_name, python/tests/test_attr_name_injection_3774.py); the passthrough attributes are judged by djust._attr_policy.passthrough_attrs (#3818: an on* name is refused with ValueError, a URL the allowlist rejects renders `#`, a submitting `type` is left out; python/tests/test_passthrough_attr_policy_3818.py) | `templatetags/live_tags.py:986`<br>`templatetags/live_tags.py:673`<br>`_attr_policy.py:171`<br>`_html.py:26`<br>`_html.py:84`<br>`templatetags/live_tags.py:757` |
| `templatetags/live_tags.py:1112` | `ColocatedHookNode.render` | 1 | S | the name is the tag's parse-time literal (plus the view's module.qualname): template/code, not request data; it is escape()'d into data-hook; the body is </script>-escaped; the nonce is escape()'d. NOT escaped: the JS-comment banner `/* COLOCATED HOOK: <name> */` interpolates the name raw, so a name carrying `</script>` or `*/` would end the script or the comment; it is a parse-time literal the template author wrote, hence not exploitable, and the sweep drives this tag with a plain name for that reason | `templatetags/live_tags.py:1127`<br>`templatetags/live_tags.py:1122`<br>`templatetags/live_tags.py:1139` |
| `templatetags/live_tags.py:1234` | `djust_skeleton` | 1 | S | shape is checked against _SKELETON_VALID_SHAPES; width/height pass style_value (the data-dj-style-* check, #3979) and every attribute goes through build_tag (escaped); class_ goes through build_tag (escaped); count is int()-clamped | `templatetags/live_tags.py:1284`<br>`templatetags/live_tags.py:1227`<br>`templatetags/live_tags.py:1293` |
| `templatetags/live_tags.py:2020` | `_render_sticky_child_html` | 2 | S | the wrapper's ids are escape()'d; the body is the child's own template render (autoescaped by the engine) stamped by _stamp_view_id, which escape()s view_id | `templatetags/live_tags.py:2074`<br>`templatetags/live_tags.py:2080`<br>`templatetags/live_tags.py:2073` |
| `templatetags/live_tags.py:2392` | `live_render` | 1 | S | ids and the CSP nonce are escape()'d, lazy['trigger'] is checked against ('flush', 'visible'), the child body is a template render stamped by _stamp_view_id. The one formerly raw piece, lazy['placeholder'], goes through conditional_escape since #3819: a marked-safe value is markup, a plain str is text (Django's own rule) | `templatetags/live_tags.py:2772`<br>`templatetags/live_tags.py:2842`<br>`templatetags/live_tags.py:2951`<br>`templatetags/live_tags.py:2953` |
| `components/templatetags/_charts.py:615` | `HeatmapNode.render` | 1 | S | cell_size int(); cell colours come from interpolate_color (a #rrggbb string built from ints); axis labels and title escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) | `components/utils.py:179`<br>`components/templatetags/_charts.py:641`<br>`components/templatetags/_charts.py:694` |
| `components/templatetags/_forms.py:33` | `slider` | 1 | S | min/max/step/value/value_end are int()'d; name, label, event and class escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) | `components/templatetags/_forms.py:85`<br>`components/templatetags/_forms.py:87` |
| `components/templatetags/_forms.py:469` | `render_confirm_dialog` | 1 | S | every kwarg is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `body` is the already-rendered tag body (Django nodelist.render, Rust block handler's rendered children), autoescaped by the engine | `components/templatetags/_forms.py:492`<br>`components/templatetags/_forms.py:542` |
| `components/templatetags/_data_display.py:66` | `render_filter_bar` | 1 | S | bar id, class, event and clear_event, every control's name, label, option value and label, date and search value and placeholder are escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); debounce is int(); `extra_html` is whatever else the template put in the bar, the Rust block handler's already-rendered children (autoescaped by the engine) with the filter comments removed, and empty for the Django tag | `components/templatetags/_data_display.py:88`<br>`components/templatetags/_data_display.py:89`<br>`components/templatetags/_data_display.py:153`<br>`components/rust_handlers.py:2964` |
| `components/templatetags/_forms.py:572` | `render_popconfirm` | 1 | S | every kwarg is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body (nodelist.render / the Rust block handler's children) | `components/templatetags/_forms.py:589`<br>`components/templatetags/_forms.py:624` |
| `components/templatetags/_forms.py:1490` | `model_table` | 1 | S | every row value is conditional_escape(str(v))'d before the table is built; page and total_pages int(); event names and labels escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) | `components/templatetags/_forms.py:1584`<br>`components/templatetags/_forms.py:1609` |
| `components/templatetags/_advanced.py:1525` | `PromptEditorNode.render` | 1 | S | the template text is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) FIRST; {{var}} tokens are \w+ and are replaced by escaped values inside <mark>; rows int() | `components/templatetags/_advanced.py:1574`<br>`components/templatetags/_advanced.py:1558` |
| `components/templatetags/_overlays.py:52` | `render_modal_description` | 1 | S | `content` is the rendered {% modal_description %} body (nodelist.render / the Rust block handler) | `components/templatetags/_overlays.py:56`<br>`components/templatetags/_overlays.py:196` |
| `components/templatetags/_inputs.py:1843` | `otp_input` | 1 | S | uid is _render_id(...): a constant prefix, a hex digest of the arguments and an integer occurrence suffix; name, label and event escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); digits int() in 1..12 | `components/templatetags/_inputs.py:1868`<br>`components/templatetags/_core_helpers.py:85`<br>`components/templatetags/_core_helpers.py:51`<br>`components/templatetags/_inputs.py:1861` |
| `components/templatetags/_inputs.py:45` | `combobox` | 1 | S | every value is escaped here (attr_text / escape / conditional_escape); the one fragment the guard cannot follow into another file is field_aria_attrs, which escapes the ids it joins | `components/templatetags/_core_helpers.py:159`<br>`components/templatetags/_inputs.py:216` |
| `components/templatetags/_overlays.py:1498` | `dj_radio_group` | 1 | S | every value is escaped here (attr_text / escape / conditional_escape); the one fragment the guard cannot follow into another file is field_aria_attrs, which escapes the ids it joins | `components/templatetags/_core_helpers.py:159`<br>`components/templatetags/_overlays.py:1571` |
| `components/templatetags/_inputs.py:1960` | `tag_input` | 1 | S | uid is _render_id(...): a constant prefix, a hex digest of the arguments and an integer occurrence suffix; name, label, placeholder, event and each tag escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) / attr_text'd | `components/templatetags/_inputs.py:1993`<br>`components/templatetags/_core_helpers.py:85`<br>`components/templatetags/_core_helpers.py:51` |
| `components/templatetags/_overlays.py:59` | `render_modal` | 2 | S | title, close event and ids escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); size from a four-key dict, role from a two-way test, heading level int() in 2..6; `content` is the rendered tag body | `components/templatetags/_overlays.py:98`<br>`components/templatetags/_overlays.py:106`<br>`components/templatetags/_overlays.py:120`<br>`components/templatetags/_overlays.py:188` |
| `components/templatetags/_overlays.py:539` | `TooltipNode.render` | 1 | S | text, position and component_id escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); tip_id is the escaped component id or a counter; content is the rendered body | `components/templatetags/_overlays.py:552`<br>`components/templatetags/_overlays.py:531` |
| `components/templatetags/_overlays.py:2106` | `code_block` | 1 | S | theme must match [A-Za-z0-9_-]+ and is escaped; language, filename and code escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); the stylesheet tag is asset_tags (format_html); the hljs JSON is escaped into data-hljs | `components/templatetags/_overlays.py:2130`<br>`components/templatetags/_overlays.py:2168` |
| `components/templatetags/_inputs.py:277` | `render_popover` | 1 | S | trigger, placement, title and ids escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body | `components/templatetags/_inputs.py:290`<br>`components/templatetags/_inputs.py:318` |
| `components/templatetags/_inputs.py:439` | `render_collapsible` | 1 | S | trigger, event and ids escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body | `components/templatetags/_inputs.py:475`<br>`components/templatetags/_inputs.py:460` |
| `components/templatetags/_inputs.py:995` | `render_context_menu` | 1 | S | label and id escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body | `components/templatetags/_inputs.py:1019`<br>`components/templatetags/_inputs.py:1006` |
| `components/templatetags/_inputs.py:1053` | `date_picker` | 1 | S | year and month are ints from calendar_month (int() of each, bounded, else today's; month_name is calendar's, #4134); the selected, range, label, error and event values escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); date_str is built from ints | `components/templatetags/_inputs.py:1100`<br>`components/utils.py:889`<br>`components/templatetags/_inputs.py:1108` |
| `components/templatetags/_layout.py:822` | `rich_select` | 1 | S | variant names match ^[a-z0-9][a-z0-9-]{0,31}$ (_VARIANT_NAME_RE); ids, names, values, labels, placeholder escaped; aria from field_aria_attrs; option bodies from _rich_select_option_html, which escapes | `components/components/rich_select.py:35`<br>`components/templatetags/_layout.py:989`<br>`components/templatetags/_layout.py:896` |
| `components/templatetags/_layout.py:1645` | `render_theme_toggle` | 1 | S | mode, icon and label come from the constant _THEME_TOGGLE_MODES; current, event, class and id escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); the icons are render_icon output | `components/templatetags/_layout.py:1638`<br>`components/templatetags/_layout.py:1662` |
| `components/templatetags/_workflows.py:684` | `render_dropdown_menu` | 1 | S | label, event, class and align escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); items come from render_menu_item (labels escaped, href through url_attr); a block body is the rendered tag body | `components/templatetags/_workflows.py:698`<br>`components/templatetags/_workflows.py:603`<br>`components/templatetags/_workflows.py:664` |
| `components/rust_handlers.py:2189` | `render_page_header` | 1 | S | title, subtitle, description and class escaped (attr_text / conditional_escape: #4009); the breadcrumb and actions slots are rendered tag bodies (#4331) | `components/rust_handlers.py:2194`<br>`components/rust_handlers.py:2197` |
| `components/rust_handlers.py:2650` | `_root_layout_html` | 1 | S | the one renderer of the four core layout handlers (AppShell, AppSidebar, AppHeader, AppContent): it joins, in the order `_render_root_parts` lists them, byte slices of `content` and wrapper text. `content` is the block body the engine hands a handler as an already-rendered SafeString (registry.rs, call_block_handler_with_py_sidecar and call_core_root_layout, #2379; pinned by test_safe_markup_guard_3820.py), and a slice is cut where `_layout_body_part` put it: at the UTF-8 offsets of str positions, so no character is split. The wrapper text is constant markup, except AppShellHandler's opening tag, whose id and class are escaped with attr_text (whatever they are marked as, #4009) | `components/rust_handlers.py:2651`<br>`components/rust_handlers.py:2670`<br>`components/rust_handlers.py:2676`<br>`components/rust_handlers.py:2647` |
| `assets/tags.py:190` | `_tag` | 3 | S | the href / src is the asset's URL from the developer's asset manifest (`AssetFile.url`) or `static()` of the manifest's path; the integrity is the manifest's hash; `cors` is a constant attribute. format_html escapes each value | `assets/tags.py:191`<br>`assets/tags.py:186`<br>`assets/tags.py:192` |
| `pwa/manifest.py:256` | `generate_apple_touch_icon_tags` | 2 | S | the icon src and sizes come from the developer's PWA icon configuration (or the constant default `/static/icons/apple-touch-icon.png`); format_html escapes each value | `pwa/manifest.py:268` |
| `pwa/manifest.py:223` | `generate_manifest_link_tag` | 1 | S | manifest_url is the URL of the PWA manifest the developer configures; format_html escapes it | `pwa/manifest.py:233` |
| `templatetags/djust_pwa.py:106` | `djust_pwa_manifest` | 1 | S | the href is a `data:application/manifest+json,` URI of json.dumps of the manifest dict the developer's PWA settings build (a manifest link is fetched as JSON, never run); format_html escapes it | `templatetags/djust_pwa.py:175`<br>`templatetags/djust_pwa.py:174` |
| `components/rust_handlers.py:480` | `AccordionHandler.render_kwargs` | 1 | S | the one renderer of the tag on both engines (#4331). The id is attr_text; `content` is the rendered block body (a SafeString, see `_root_layout_html`), copied in slices cut at the markers AccordionItemHandler writes (`<!--djust-accordion-item:` + a hex payload: escaped data cannot spell `<!--`). A marked item is replaced only when the bytes after its marker are exactly the standalone markup `_accordion_item_standalone` rebuilds from the payload around the item's own body, whose length the payload carries; the replacement is `_accordion_item_parts` again (every value in it through attr_text or escape, component_id through component_id_attr) around that same body slice. Anything else is copied as it is | `components/rust_handlers.py:481`<br>`components/rust_handlers.py:484`<br>`components/rust_handlers.py:501`<br>`components/rust_handlers.py:514`<br>`components/rust_handlers.py:415`<br>`components/rust_handlers.py:425` |
| `components/rust_handlers.py:529` | `AccordionItemHandler.render_kwargs` | 1 | S | the marker is a literal around the hex of a JSON payload (only 0-9a-f); `before` / `after` are `_accordion_item_parts` (every value through attr_text or escape, #4331); `content` is the rendered block body (a SafeString, see `_root_layout_html`), placed in element text as the engine rendered it | `components/rust_handlers.py:539`<br>`components/rust_handlers.py:538`<br>`components/rust_handlers.py:415` |
| `components/rust_handlers.py:2979` | `FormArrayHandler.render_kwargs` | 1 | S | the one renderer of the tag's markup on both engines (#4331): name, events and class through attr_text, the add label through conditional_escape (text), min / max int()-coerced, a default row's value through attr_text (#3904). `row_bodies` are the tag's body rendered once per row by the template engine (FormArrayNode, which the Rust engine runs too through the raw-body route), placed in element text as rendered, as any block body is | `components/rust_handlers.py:3025`<br>`components/rust_handlers.py:2990`<br>`components/rust_handlers.py:2994`<br>`components/templatetags/_workflows.py:450` |
| `components/rust_handlers.py:2415` | `NavMenuHandler.render_kwargs` | 1 | S | the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. class, id and toggle event escaped (attr_text / escape in an attribute); brand and hamburger built from escaped values and component_id_attr; in `content` the marker NavItemHandler writes right after an item's `<li class="...` is replaced by literal text (`">` or ` dj-nav__item--active">`); the marker carries conditional_escape of a hex key and starts with `<!--`, which escaped data cannot spell | `components/rust_handlers.py:2448`<br>`components/rust_handlers.py:2453`<br>`components/rust_handlers.py:2482` |
| `components/rust_handlers.py:2511` | `NavItemHandler.render_kwargs` | 1 | S | the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. label through conditional_escape, the event through attr_text, the href through data_url_attr; `mark` is a literal comment around conditional_escape of the hex of a JSON pair (only 0-9a-f); `content` is the rendered body, placed whole inside the dropdown list | `components/rust_handlers.py:2512`<br>`components/rust_handlers.py:2482`<br>`components/rust_handlers.py:2538` |
| `components/rust_handlers.py:2283` | `SidebarHandler.render_kwargs` | 1 | S | the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. id, class and toggle event through attr_text, the title through conditional_escape, the toggle's component id through component_id_attr; `content` is the rendered body, in which `_SIDEBAR_ACTIVE_MARK` (a literal `<!--djust-sidebar-key:` + hex + `-->` followed by the literal opening of a link SidebarItemHandler wrote) is replaced by literal text only (`_link` returns one of four constant strings); escaped data cannot spell `<!--` | `components/rust_handlers.py:2284`<br>`components/rust_handlers.py:2320`<br>`components/rust_handlers.py:2315` |
| `components/rust_handlers.py:2342` | `SidebarItemHandler.render_kwargs` | 1 | S | the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. label and icon through conditional_escape, the event through attr_text, the href through data_url_attr; `mark` is a literal comment around conditional_escape of the hex of a JSON pair (only 0-9a-f, `_nav_active_key`); `content` is the rendered body, placed whole inside the submenu | `components/rust_handlers.py:2343`<br>`components/rust_handlers.py:2359`<br>`components/rust_handlers.py:2482` |
| `components/rust_handlers.py:2844` | `ToolbarHandler.render_kwargs` | 1 | S | the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. id, class, size and variant through attr_text (a default id is `_stable_id`: a prefix and hex digest); `body` is `_toolbar_groups(content)`: slices of the rendered body cut at the offsets `_ToolbarPartsParser` finds (the start and end of a top-level element, so each slice starts and ends between elements), joined with the literal group wrapper | `components/rust_handlers.py:2846`<br>`components/rust_handlers.py:2861`<br>`components/rust_handlers.py:2823` |
| `components/rust_handlers.py:2233` | `PageHeaderHandler.render` | 1 | S | html is render_page_header output (its operands escaped, its own audited sink); `content` (the rendered block body) is cut at the first literal `<div class="dj-page-header__actions">` (the wrapper page_header_actions renders), and the actions half is spliced in only before the fixed closing tail, so escaped data cannot spell either boundary (#4331) | `components/rust_handlers.py:2237`<br>`components/rust_handlers.py:2244`<br>`components/rust_handlers.py:2246` |
| `components/rust_handlers.py:859` | `DataTableHandler.render_kwargs` | 1 | S | the one implementation of the tag since #3869 (render parses the Rust engine's operands, the Django engine's simple tag hands render_kwargs the same operands as Python values), so one sink serves both engines. Everything the guard cannot see through is the row URL: _row_href(row, key) is str(url_attr(_row_text(row, key), honor_safe=False)) (the one URL rule every component uses, #3887/#3894), placed only inside the quoted data-href / href of a row or a link cell; the guard judges an escaper's output returned through a helper again where it lands and does not follow str() of it. The nested _dbtn(val, label) (density toggle) is proved since #3845 (its only call sites pass literals); the rest of the table (cells, toolbar, search, pagination, footer) is proved by the guard: every kw value is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) or int()-coerced where it is read, the footer aggregates are sum/min/max/round/len of float() values | `components/rust_handlers.py:787`<br>`components/rust_handlers.py:1559`<br>`components/rust_handlers.py:1950`<br>`components/rust_handlers.py:1959` |
| `js.py:513` | `JSChain.__html__` | 1 | S | the value is json.dumps(self.ops) through escape_json_for_script, which neutralises < > & and U+2028/9, so it cannot end an inline <script> element; it is NOT attribute-safe (the JSON's own quotes end a quoted value) and the docstring says so. Flagged since #3848 because the guard clears escape_json_for_script only for json.dumps output placed in script text, and cannot follow self.to_json(): JSChain carries a class decorator (@dataclass(frozen=True)), so the guard does not trust its methods or attributes (a dataclass field is a default the constructor replaces); __getattr__ is not the cause | `js.py:538`<br>`js.py:508` |
<!-- audit-table:end -->

Refs #3774, #3766, #3775, #3818, #3819, #3820, #3824.
