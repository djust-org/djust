//! Template renderer that converts AST nodes to output strings
use djust_core::context::LiteralOutput;

use crate::filters;
use crate::inheritance::TemplateLoader;
use crate::parser::Node;
use crate::provenance::RenderOutput;
use crate::registry::TagArg;
use djust_core::decimal::python_float_repr;
use djust_core::{Context, DjangoRustError, Encoded, EqClass, Result, Value};
use once_cell::sync::Lazy;
use pyo3::types::PyAnyMethods;
use pyo3::{Py, PyAny, Python};
use regex::Regex;
use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, Ordering};

// Dynamic include operands are resolved by the renderer, after JIT field
// extraction. Track their nested include scope on this thread so a literal
// include inside a dynamically selected template is also checked.
thread_local! {
    static DYNAMIC_INCLUDE_DEPTH: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

struct DynamicIncludeGuard(bool);

impl DynamicIncludeGuard {
    fn enter(active: bool) -> Self {
        if active {
            DYNAMIC_INCLUDE_DEPTH.with(|depth| depth.set(depth.get() + 1));
        }
        Self(active)
    }
}

impl Drop for DynamicIncludeGuard {
    fn drop(&mut self) {
        if self.0 {
            DYNAMIC_INCLUDE_DEPTH.with(|depth| depth.set(depth.get() - 1));
        }
    }
}

/// Whether executed partial calls can reach a cycle. Uncalled definitions do
/// not execute. Registry identity distinguishes same-named helpers in files.
fn contains_recursive_partial(nodes: &[Node]) -> bool {
    analyze_recursive_partials(nodes).0
}

fn analyze_recursive_partials(nodes: &[Node]) -> (bool, usize) {
    fn walk(
        nodes: &[Node],
        active: &mut HashSet<(usize, String)>,
        completed: &mut HashSet<(usize, String)>,
    ) -> bool {
        for node in nodes {
            match node {
                Node::PartialCall { name, registry, .. } => {
                    let Some(registry) = registry.as_ref().and_then(|r| r.upgrade()) else {
                        return true; // Cannot prove that an unbound call is safe.
                    };
                    let key = (std::sync::Arc::as_ptr(&registry) as usize, name.clone());
                    if completed.contains(&key) {
                        continue;
                    }
                    if !active.insert(key.clone()) {
                        return true;
                    }
                    let recursive = registry
                        .bodies
                        .get(name)
                        .is_none_or(|body| walk(body, active, completed));
                    active.remove(&key);
                    if recursive {
                        return true;
                    }
                    completed.insert(key);
                }
                Node::PartialDef { inline: false, .. } => {}
                _ => {
                    if node
                        .child_lists()
                        .into_iter()
                        .flatten()
                        .any(|child| walk(child, active, completed))
                    {
                        return true;
                    }
                }
            }
        }
        false
    }
    let mut completed = HashSet::new();
    let found = walk(nodes, &mut HashSet::new(), &mut completed);
    (found, completed.len())
}

// Python sets this process-wide flag when loading the extension. Django's
// installed version is fixed for the process; pure Rust users default to the
// earlier Django-compatible behavior.
static DJANGO_6_OR_LATER: AtomicBool = AtomicBool::new(false);

/// Configure template behavior for the installed Django version.
pub fn set_django_forloop_length(enabled: bool) {
    DJANGO_6_OR_LATER.store(enabled, Ordering::Relaxed);
}

/// Whether to match the Django 6+ template semantics.
pub(crate) fn django_6_or_later() -> bool {
    DJANGO_6_OR_LATER.load(Ordering::Relaxed)
}

/// `{% djust_audio %}` markup around the escaped manifest. Must stay
/// byte-identical to `djust_audio` in `python/djust/templatetags/live_tags.py`
/// (the Django-engine path); `tests/unit/test_audio.py` pins the two together.
const DJUST_AUDIO_OPEN: &str = "<div dj-audio=\"";
const DJUST_AUDIO_CLOSE: &str = concat!(
    "\">",
    "<div dj-update=\"ignore\" data-audio-controls>",
    "<button type=\"button\" data-audio-toggle aria-pressed=\"false\">",
    "<svg width=\"18\" height=\"18\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" ",
    "stroke-width=\"1.7\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\">",
    "<path d=\"M11 5 6 9H3v6h3l5 4V5Z\"/><path d=\"M15 8a6 6 0 0 1 0 8M18 5a10 10 0 0 1 0 14\"/>",
    "</svg><span data-audio-label>Enable sound</span></button>",
    "<label><span>Volume</span><input data-audio-volume type=\"range\" min=\"0\" max=\"1\" ",
    "step=\"0.05\" value=\"0.5\" aria-label=\"Sound volume\"></label>",
    "<output data-audio-level aria-hidden=\"true\">50%</output>",
    "<span data-audio-status role=\"status\">Sound off</span>",
    "</div></div>",
);

/// Should this render emit the `<!--dj-if-->` VDOM markers (#2519)?
///
/// Two bodies, one seam. With the `liveview` feature (the default) the
/// answer is the render-time flag on the `Context` — `true` on the LiveView
/// path, `false` on the plain entries. Without the feature the engine is
/// the plain Django backend and the markers are never built, whatever the
/// `Context` says. The `Node::If` arm branches on this ONE helper so the
/// legacy placeholder (#295) and the boundary pair (#1358/#1832) cannot
/// drift apart (#1646).
#[cfg(feature = "liveview")]
#[inline]
fn dj_if_markers_enabled(ctx: &Context) -> bool {
    ctx.emit_dj_if_markers()
}

#[cfg(not(feature = "liveview"))]
#[inline]
fn dj_if_markers_enabled(_ctx: &Context) -> bool {
    false
}

/// Regex for {% spaceless %}: matches whitespace between > and <
static SPACELESS_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r">\s+<").unwrap());

/// Built-in filters whose output is already HTML-safe (escaped or
/// HTML-producing) and so must NOT be auto-escaped again when they are the
/// last filter in a chain. Single source of truth shared by the
/// `Node::Variable`, `Node::InlineIf`, and `get_value_safe` (`{% firstof %}` /
/// `{% cycle %}`) render paths — hoisted from three inline copies to prevent
/// parallel-path drift (CLAUDE.md #1646, issue #1692). Mirrors Django's
/// `is_safe`/`needs_autoescape` semantics. NAME-based check is additive: it
/// only ever marks MORE values safe, and only for these established names —
/// never under-escapes a plain/unknown filter's output.
/// Membership here is earned by ESCAPING THE INPUT INTERNALLY, not by producing
/// markup. Django's `is_safe=True` on a markup-producing filter always comes
/// paired with an `escape()` inside the filter body; a name added here whose
/// filter does not escape becomes an XSS sink for every template that uses it.
/// `linebreaks`/`linebreaksbr` were added in #2259 together with the escape in
/// `filters::linebreaks`/`linebreaksbr` — one change, never separable.
///
/// #2284 made that internal escape CONDITIONAL for the four names Django
/// registers `needs_autoescape=True` (`linebreaks`, `linebreaksbr`, `urlize`,
/// `urlizetrunc`), and the membership survives because the reason widened
/// rather than weakened. Each of those four now emits safe output under BOTH
/// arms of `autoescape = not input_was_safe`:
///
/// * `input_was_safe == false` — the filter escapes its input, as before. This
///   is every value that reached the filter without `mark_safe` / `|safe`,
///   i.e. all hostile input.
/// * `input_was_safe == true` — the escape is skipped, but only because the
///   context or an earlier safe filter already declared the value safe. Django
///   makes exactly this trade in `defaultfilters.linebreaks` et al.
///
/// So the invariant this list depends on — "nothing unescaped that was not
/// deliberately marked safe reaches the page through these names" — is
/// unchanged. A future `needs_autoescape` name added here must satisfy the same
/// two-arm reading, not just the first.
///
/// `linenumbers` was deliberately NOT here until #2291, on the argument that it
/// escapes per line where djust escaped the whole output and the two are
/// byte-identical because everything it adds is escape-invariant. That was
/// true, and beside the point: it holds only while the render-time escape
/// actually RUNS, and a later `|safe` suppresses exactly that. It now escapes
/// inside `add_linenumbers` and is listed below — the escape and the grant are
/// one change, and neither is correct without the other.
///
/// `escape` joined this list in the same commit that made it escape its own
/// input (#2281): Django's `escape_filter` is `conditional_escape` and returns
/// a `SafeString`, so the grant is earned inside the filter body — and, as with
/// every other name here, may not be present without it. It is the same defect
/// as `linenumbers` above, found by the same sweep.
///
/// `join` is deliberately NOT here even though Django's returns
/// `mark_safe(data)`, because Django's returns the value UNTOUCHED and unsafe
/// on the `TypeError` a non-iterable raises. A name in this list cannot express
/// "safe on one branch", so `join` reports per call through
/// `filters::builtin_produced_safe` instead.
///
/// `safeseq` LEFT this list in #2283. Django's `safeseq` is
/// `[mark_safe(obj) for obj in value]` — it marks the ITEMS and never the
/// sequence, so `{{ items|safeseq }}` rendered on its own escapes the list's
/// `repr` in Django while djust emitted it raw. The item-level grant it really
/// carries now lives in [`ITEM_SAFE_OUTPUT_FILTERS`].
const SAFE_OUTPUT_FILTERS: [&str; 10] = [
    "safe",
    "escape",
    "force_escape",
    "json_script",
    "urlize",
    "urlizetrunc",
    "unordered_list",
    "linebreaks",
    "linebreaksbr",
    // Joined the list with #2291: it now escapes each line inside the filter
    // body, which is what earns the grant — see `add_linenumbers`.
    "linenumbers",
];

/// Django's THIRD safety granularity: filters whose output is a sequence of
/// `SafeData` ITEMS while the sequence object itself is an ordinary list
/// (#2283).
///
/// `safeseq` is `[mark_safe(obj) for obj in value]` and `escapeseq` is
/// `[conditional_escape(obj) for obj in value]`. Neither calls `mark_safe` on
/// the list, so:
///
/// * rendering the sequence directly escapes its `repr` — the sequence is not
///   `SafeData`, which is why neither name belongs in [`SAFE_OUTPUT_FILTERS`];
/// * `join` and `unordered_list` DO see the grant, because they are the two
///   built-ins that `conditional_escape` per item rather than escaping their
///   whole output.
///
/// That is the entire observable difference, and it is what makes
/// `{{ items|safeseq|join:", " }}` — the documented reason `safeseq` exists —
/// emit its items live while `{{ items|safeseq }}` does not.
const ITEM_SAFE_OUTPUT_FILTERS: [&str; 2] = ["safeseq", "escapeseq"];

/// Filters that hand back the SAME item objects they were given, so an
/// item-level grant survives them — `{{ l|safeseq|slice:":3"|join:"" }}` is
/// live in Django because `slice` returns the very `SafeString`s `safeseq`
/// made.
///
/// Deliberately SHORT. Anything not named here drops the grant, which is the
/// escaping direction: a filter that rebuilds items (`make_list`, which splits
/// the sequence's `repr` into fresh plain characters) must not inherit it.
///
/// `dictsort` / `dictsortreversed` were here for one review round and are a
/// worked example of why the list stays short. They preserve item identity in
/// Django — but only on the path Django reaches, and Django's body is
/// `except (AttributeError, TypeError): return ""`, so for a list of STRINGS
/// (every quoted key) it destroys the sequence entirely. djust's `dictsort`
/// does not reproduce that failure, so it returned the list intact and carried
/// the grant onto items Django had already thrown away:
/// `{{ hostile|safeseq|dictsort:"x"|join:"" }}` was LIVE in djust and `''` in
/// Django, on data nothing had ever marked safe — 32 such cells across the two
/// names, ten argument spellings and both consumers.
///
/// Only a bare-integer key (`dictsort:0`) reaches Django's sorting path for a
/// list of strings, so the grant this bought was worth ~nothing and cost an
/// XSS.
///
/// `filters::dictsort_resolve_all` has since given `dictsort` Django's
/// `except (AttributeError, TypeError): return ""` branch, which retires the
/// class at its root — the sequence Django discarded is discarded here too, in
/// BOTH chain orders rather than only `safeseq|dictsort`. That makes re-adding
/// these names *permissible* and not *necessary*, so they stay out: the only
/// cell it would buy is `{{ l|safeseq|dictsort:0|join }}`, and the residual
/// divergence there is djust escaping where Django does not — the safe
/// direction, and unchanged from before #2283.
const ITEM_SAFETY_PRESERVING_FILTERS: [&str; 1] = ["slice"];

/// Does the value this filter produced have safe ITEMS?
///
/// The companion of [`filter_output_is_safe`] for the item granularity, and
/// like it, ASSIGNED per filter rather than OR-ed over the chain — a filter
/// that is neither a producer nor a preserver re-taints the items, exactly as
/// a plain filter re-taints the container.
pub(crate) fn filter_output_items_are_safe(
    filter_name: &str,
    input_items_were_safe: bool,
    input_was_safe: bool,
) -> bool {
    // `!input_was_safe` is Django's collapse, not a hedge. `safeseq` builds a
    // list of `SafeString`s; `FilterExpression.resolve` then applies the
    // `is_safe=True` arm, and `mark_safe(list)` is `SafeString(str(list))` — a
    // STRING of the list's repr. So when the INPUT was already safe, Django's
    // value stops being a sequence at all and the item-level grant is gone
    // with it; only when the input was unsafe does the plain list of safe
    // items survive to reach `join` / `unordered_list`. Granting items when
    // the input was safe made `{{ l|safe|safeseq|unordered_list }}` emit raw
    // `<` characters where Django escapes them.
    (ITEM_SAFE_OUTPUT_FILTERS.contains(&filter_name) && !input_was_safe)
        || (input_items_were_safe && ITEM_SAFETY_PRESERVING_FILTERS.contains(&filter_name))
}

/// Django's `is_safe=True` built-in filters — the ones that **preserve** the
/// safety they were **given**.
///
/// This is a DIFFERENT PROPERTY from [`SAFE_OUTPUT_FILTERS`] and the two lists
/// must never be merged (#2274):
///
/// * `SAFE_OUTPUT_FILTERS` — "marks its own output safe UNCONDITIONALLY",
///   because the filter escapes its input internally and then emits markup of
///   its own. `urlize` is one; its output is safe whatever went in.
/// * this list — "returns safe output IF AND ONLY IF the input was already
///   safe". `lower` is one; `{{ p|lower }}` on hostile input is still escaped
///   at render time, and only `{{ p|safe|lower }}` comes out live.
///
/// A name may legitimately appear in both (`safe`, `linebreaks`, `urlize`, …):
/// Django registers them `is_safe=True` *and* they mark their own output, and
/// the unconditional arm simply wins first. The list below is therefore
/// Django's `is_safe=True` registry set VERBATIM — all 36 of them — which is
/// what makes it mechanically checkable rather than a judgement call.
/// `test_is_safe_set_matches_djangos_registry` in
/// `python/tests/test_safe_survives_is_safe_filter_2274.py` enumerates
/// `django.template.defaultfilters.register.filters` at test time and fails on
/// any drift in either direction, so a Django release that flips a flag is a
/// red test rather than a silent divergence.
///
/// NOT a licence to under-escape: this arm only ever fires when the value
/// reaching the filter was ALREADY exempt from escaping — either the context
/// marked it safe (`mark_safe()` in the view) or an earlier `|safe` /
/// safe-output filter did. Hostile input that was never marked safe is
/// unaffected by every name here.
const IS_SAFE_FILTERS: [&str; 36] = [
    "addslashes",
    "capfirst",
    "center",
    "escape",
    "escapeseq",
    "filesizeformat",
    "floatformat",
    "force_escape",
    "iriencode",
    "join",
    "json_script",
    "last",
    "linebreaks",
    "linebreaksbr",
    "linenumbers",
    "ljust",
    "lower",
    "phone2numeric",
    "pprint",
    "random",
    "rjust",
    "safe",
    "safeseq",
    "slice",
    "slugify",
    "stringformat",
    "striptags",
    "title",
    "truncatechars",
    "truncatechars_html",
    "truncatewords",
    "truncatewords_html",
    "unordered_list",
    "urlize",
    "urlizetrunc",
    "wordwrap",
];

/// Does the built-in filter `name` return safe output for safe input, whatever
/// its argument? `escape` is left out: `{% filter %}` refuses it.
pub(crate) fn keeps_safe_input_safe(name: &str) -> bool {
    // These return something other than a string built from the input.
    const NOT_A_STRING: [&str; 6] = [
        "escapeseq",
        "join",
        "last",
        "random",
        "safeseq",
        "unordered_list",
    ];
    name != "escape"
        && IS_SAFE_FILTERS.contains(&name)
        && !NOT_A_STRING.contains(&name)
        && !crate::filter_registry::is_registered_custom_filter(name)
}

/// Is the value a filter just produced exempt from auto-escaping?
///
/// **LAST filter wins.** Call this once per filter, assigning (never OR-ing)
/// the result, so a later plain filter re-taints — which is Django's rule:
/// `FilterExpression.resolve` marks the value safe only when THE FILTER IT JUST
/// RAN is `is_safe`, so `{{ p|linebreaks|upper }}` is escaped because `upper`
/// is registered `is_safe=False`.
///
/// `input_was_safe` is the safety of the value going IN — the seed is the
/// context's own `mark_safe` flag for the variable, and each iteration feeds
/// its own result forward. That is Django's second term, and its absence was
/// issue #2274: `django/template/base.py` reads
///
/// ```text
/// new_obj = func(obj, *arg_vals)
/// if getattr(func, "is_safe", False) and isinstance(obj, SafeData):
///     obj = mark_safe(new_obj)
/// ```
///
/// where `obj` is the INPUT. Without the input term `{{ p|safe|lower }}` came
/// out escaped — `|safe` was undone by the very next filter.
///
/// Extracted in #2259 because the three call sites had drifted and one of them
/// said in a comment that they had not: `get_value_safe` applied the name check
/// per filter (correct) while the `Node::Variable` and `Node::InlineIf` arms
/// applied it as `filters.iter().any(...)` over the WHOLE chain, which marks the
/// output safe when a safe filter appears anywhere — even in the middle. That
/// made `{{ p|urlize|upper }}` and `{{ p|safe|upper }}` diverge from Django on
/// an unmodified build, and adding `linebreaks` to the list above would have
/// widened the same divergence to a fourth name instead of leaving it where it
/// was. One helper, three callers, no room to drift again (#1646).
///
pub(crate) fn filter_output_is_safe(
    filter_name: &str,
    produced_safe: bool,
    input_was_safe: bool,
) -> bool {
    // `produced_safe` is a genuine runtime `SafeString` — a custom filter that
    // `mark_safe()`d its result without the static `is_safe=True` flag (#1660).
    produced_safe
        || SAFE_OUTPUT_FILTERS.contains(&filter_name)
        // Django's case 1 (#2274): `is_safe=True` AND the input was `SafeData`.
        // BOTH terms are load-bearing — dropping `input_was_safe` would mark
        // `{{ hostile|lower }}` safe and is a direct XSS.
        //
        // The same rule applied to a PROJECT filter (#2548): a custom filter's
        // `is_safe=True` is "keeps a safe input safe", never "makes the output
        // safe". Until #2548 the custom-filter term stood on its own, outside
        // this conjunction, so `{{ hostile|shout }}` came out raw for any
        // plain-return `is_safe=True` filter (and for `humanize`'s `intcomma`).
        // One arm for both name sources: a future fourth term has to pick a
        // side of `input_was_safe &&`, and the only terms outside it are the
        // two that EARN the grant — a runtime `SafeString`, or a built-in that
        // escapes internally.
        || (input_was_safe
            && (IS_SAFE_FILTERS.contains(&filter_name)
                || crate::filter_registry::is_custom_filter_safe(filter_name)))
}

/// Returns ``true`` if the (parser-preserved) filter argument string is a
/// quoted literal — i.e. starts and ends with matching single or double
/// quotes. Used to drive the custom-filter fallback's arg-resolution
/// policy (#1121): quoted args are passed through as literals; bare
/// identifiers are first resolved against the template context.
fn is_quoted_arg(arg: &str) -> bool {
    arg.len() >= 2
        && ((arg.starts_with('"') && arg.ends_with('"'))
            || (arg.starts_with('\'') && arg.ends_with('\'')))
}

/// Returns ``true`` if any node in `nodes` may contribute element-level
/// HTML output (as opposed to text-only output). Used by the `Node::If`
/// renderer to decide whether to emit `<!--dj-if id="if-N"-->`/
/// `<!--/dj-if-->` boundary markers (Iter 1 of issue #1358).
///
/// Pure-text conditionals — branches that emit only `Node::Text`
/// fragments without HTML tags, `Node::Variable` (escaped output),
/// or `Node::InlineIf` (text expression) — don't need keyed
/// boundaries because text positions are inherently sibling-stable
/// in the rendered DOM. Element-bearing branches do, because the
/// VDOM differ in Iter 3 will key off these markers when
/// conditionals flip and subtree shapes change.
///
/// Conservative classification: any AST node that can possibly
/// produce a `<` character in its output (Custom tags, Components,
/// Block, Include, Static, etc.) is treated as element-bearing.
/// Misclassifying an exotic text-only path as element-bearing only
/// emits redundant comments (which browsers ignore) — the safe
/// direction.
/// The safety grant one `{% for %}` item carries, at the two granularities a
/// loop can bind (#2361).
///
/// `second` exists because `{% for k, v in d.items %}` binds the two halves of
/// a `(key, value)` pair to separate names, and only the VALUE half can carry
/// a mark — a dict key is never `mark_safe`d, and `{{ k }}` must stay escaped.
/// Nothing wider is modelled: a normalised sequence's items are dict values or
/// 2-tuples, and there is no third shape for a provenance lookup to describe.
#[derive(Clone, Copy, Default)]
struct ItemGrant {
    /// The item bound to a single loop variable.
    whole: bool,
    /// The SECOND component, when the item is a `(key, value)` pair.
    second: bool,
}

/// Per-ITEM safety for a `{% for %}` over a dict VIEW, looked up BY KEY (#2361).
///
/// # The two spellings this reconciles
///
/// `rust_bridge._collect_safe_keys` walks the context and writes one dotted
/// path per `SafeString` it finds, spelling a dict's paths **by key name** —
/// `{"a": mark_safe(…)}` under `p` becomes `p.a`. The loop's positional
/// mapping ([`Context::set_loop_mapping`]) instead asserts the loop variable
/// IS `<iterable>.<index>`, so for `{% for v in p.values %}` it would look for
/// `p.values.0`. Neither spelling is wrong; they simply never produce the same
/// string, so the mark was missed and the value escaped.
///
/// This resolves the grant the way the collector wrote it: item `i` came from
/// key `k`, so its grant lives at `<prefix>.<k>`. That is why the positional
/// mapping is still correctly refused for a normalised operand — and why this
/// does NOT reintroduce the #2334 collision it is refused for. That collision
/// is a POSITIONAL lookup landing on a NAMED path: give a dict a key spelled
/// `"1"` whose value is marked, and a by-index mapping resolves the SECOND
/// key's mark. Here the lookup is by name on both sides, so a key can only
/// ever resolve its own value's grant.
///
/// # Four narrowings, each the escaping direction
///
/// * **The operand carries no filter.** `iterable.contains('|')` means the
///   `Value` is a filter's output and its provenance is unknown.
/// * **The expression really is `<prefix>.values` / `<prefix>.items`, and
///   `<prefix>` really resolves to the `Value::Object` the view is of.** A
///   `DictView` reaching this arm any other way has no known prefix, so it
///   gets nothing.
/// * **A key containing a `.` is refused.** `_collect_safe_keys` writes
///   `f"{prefix}.{key}"`, so `p.a.b` is BOTH `{"a.b": …}` and
///   `{"a": {"b": …}}` and no lookup can tell them apart. Refusing escapes.
/// * **The granted item is a `Value::String`.** `mark_safe_keys` accumulates
///   and is never cleared (#2300), so a path marked in one render survives
///   into the next; a later render putting a container at that key must not
///   inherit the grant. The same narrowing, for the same reason, guards
///   [`Context::items_are_safe`].
fn dict_view_item_grants(
    iterable: &str,
    kind: djust_core::DictViewKind,
    items: &[Value],
    context: &Context,
) -> Vec<ItemGrant> {
    use djust_core::DictViewKind;

    // `Keys` grants nothing: a key is not a thing `mark_safe` can mark.
    let suffix = match kind {
        DictViewKind::Values => "values",
        DictViewKind::Items => "items",
        DictViewKind::Keys => return Vec::new(),
    };

    let expr = iterable.trim();
    if expr.contains('|') {
        return Vec::new();
    }
    let Some((prefix, last)) = expr.rsplit_once('.') else {
        return Vec::new();
    };
    if last != suffix {
        return Vec::new();
    }
    let Some(Value::Object(map)) = context.get(prefix) else {
        return Vec::new();
    };

    map.keys()
        .take(items.len())
        .enumerate()
        .map(|(i, key)| {
            let key_text = key.to_display_string();
            if key_text.contains('.') {
                return ItemGrant::default();
            }
            // `is_safe` rather than a raw `safe_keys` probe so a dict reached
            // through a loop alias resolves too: inside
            // `{% for row in rows %}`, `row.a` resolves to `rows.<i>.a`.
            if !context.is_safe(&format!("{prefix}.{key_text}")) {
                return ItemGrant::default();
            }
            match kind {
                DictViewKind::Values => ItemGrant {
                    whole: matches!(items.get(i), Some(Value::String(_))),
                    second: false,
                },
                // Each item is a 2-`Tuple` `(key, value)`. The PAIR is not
                // safe — `{{ x }}` over it renders a tuple repr Django
                // escapes — only its second element is.
                DictViewKind::Items => ItemGrant {
                    whole: false,
                    second: matches!(
                        items.get(i),
                        Some(Value::Tuple(parts)) if matches!(parts.get(1), Some(Value::String(_)))
                    ),
                },
                DictViewKind::Keys => ItemGrant::default(),
            }
        })
        .collect()
}

fn nodes_contain_elements(nodes: &[Node]) -> bool {
    nodes.iter().any(node_is_element_bearing)
}

fn node_is_element_bearing(node: &Node) -> bool {
    match node {
        Node::Located { nodes, .. } => nodes_contain_elements(nodes),
        // Text nodes only contribute elements when their literal
        // content includes a `<`. A `<` strongly implies an HTML
        // tag; a `<` inside textual prose like "if 3 < 4" would
        // still be classified as element-bearing here, which is
        // safe (extra comment — no observable effect).
        Node::Text(s) => s.contains('<'),
        // Variable substitution is HTML-escaped at render time —
        // never produces raw element content.
        Node::Variable(_, _, _) => false,
        // Inline-if produces a single text expression (escaped or
        // not, but no structural HTML).
        Node::InlineIf { .. } => false,
        // Comments never contribute elements.
        Node::Comment => false,
        // `{% csrf_token %}` renders an `<input type="hidden" ...>`
        // element when a token is present (`renderer.rs` line ~750).
        // It MUST be classified as element-bearing so
        // `{% if request.method == "POST" %}{% csrf_token %}{% endif %}`
        // emits boundary markers (Stage 11 MUST-FIX on PR #1363).
        // It can render as the empty string when the context has no
        // token (LiveView re-renders without request context — see
        // #696), but the classifier is conservative: emitting an
        // unused marker pair is harmless (browsers ignore comments)
        // while a missed marker breaks Iter 3's differ.
        Node::CsrfToken => true,
        // `{% djust_audio %}` always renders its control `<div>`s.
        Node::DjustAudio => true,
        // Other static text-emitting tags — none produce elements
        // unless the user template itself surrounds them with HTML
        // (which would appear in adjacent Text nodes).
        Node::Now(_)
        | Node::WidthRatio { .. }
        | Node::FirstOf { .. }
        | Node::TemplateTag(_)
        | Node::Cycle { .. }
        | Node::ResetCycle { .. }
        | Node::Load(_)
        | Node::Extends(_)
        | Node::AssignTag { .. } => false,
        // Recurse into branches.
        Node::If {
            true_nodes,
            false_nodes,
            ..
        } => nodes_contain_elements(true_nodes) || nodes_contain_elements(false_nodes),
        Node::For {
            nodes, empty_nodes, ..
        } => nodes_contain_elements(nodes) || nodes_contain_elements(empty_nodes),
        Node::Block { nodes, .. } => nodes_contain_elements(nodes),
        Node::With { nodes, .. } => nodes_contain_elements(nodes),
        Node::Spaceless { nodes, .. } => nodes_contain_elements(nodes),
        Node::AutoEscape { nodes, .. } => nodes_contain_elements(nodes),
        Node::Filter { nodes, .. } => nodes_contain_elements(nodes),
        Node::IfChanged {
            nodes, else_nodes, ..
        } => nodes_contain_elements(nodes) || nodes_contain_elements(else_nodes),
        Node::BlockSuperScope { super_nodes, nodes } => {
            nodes_contain_elements(super_nodes) || nodes_contain_elements(nodes)
        }
        // Conservative: tags that may or do produce HTML are treated
        // as element-bearing. Includes templates, components, and
        // any custom-rendered output the framework can't introspect.
        Node::Static(_)
        | Node::PartialCall { .. }
        | Node::PartialDef { .. }
        | Node::Include { .. }
        | Node::CustomTag { .. }
        | Node::BlockCustomTag { .. }
        | Node::RawBlockCustomTag { .. }
        | Node::Language { .. }
        | Node::Timezone { .. }
        | Node::Localize { .. }
        | Node::LocalTime { .. }
        | Node::UnsupportedTag { .. } => true,
    }
}

pub fn render_nodes_with_loader_mut<L: TemplateLoader>(
    nodes: &[Node],
    context: &mut Context,
    loader: Option<&L>,
) -> Result<String> {
    if context.provenance_flatten_tracking() {
        let output = render_nodes_output::<L, crate::provenance::Rendered>(nodes, context, loader)?;
        let text = output.to_string();
        Ok(context.record_provenance_flatten(output.into_authored_output(), text))
    } else {
        render_nodes_output::<L, String>(nodes, context, loader)
    }
}

pub fn render_node_with_loader_mut<L: TemplateLoader>(
    node: &Node,
    context: &mut Context,
    loader: Option<&L>,
) -> Result<String> {
    render_node_output::<L, String>(node, context, loader)
}

pub fn render_nodes(nodes: &[Node], context: &Context) -> Result<String> {
    render_nodes_with_loader(nodes, context, None::<&NoOpLoader>)
}

thread_local! {
    static RECURSION_DEPTH: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    static RECURSION_LIMIT: std::cell::Cell<usize> = const { std::cell::Cell::new(1000) };
}

/// One level of `{% partial %}` or `{% include %}`, which can both recurse.
///
/// Django's recursion is bounded by the interpreter's configurable recursion
/// limit, not a fixed template-specific limit. It is read once per outermost
/// level, including detached LiveView renders.
struct RecursionGuard;

impl RecursionGuard {
    fn enter() -> Result<Self> {
        let depth = RECURSION_DEPTH.with(|d| d.get());
        if depth == 0 {
            let limit = Python::try_attach(|py| {
                py.import("sys")
                    .and_then(|sys| sys.call_method0("getrecursionlimit"))
                    .and_then(|limit| limit.extract::<usize>())
                    .unwrap_or(1000)
            })
            .unwrap_or(1000);
            RECURSION_LIMIT.with(|l| l.set(limit));
        }
        if depth >= RECURSION_LIMIT.with(|l| l.get()) {
            return Err(DjangoRustError::TemplateRecursion);
        }
        RECURSION_DEPTH.with(|d| d.set(depth + 1));
        Ok(RecursionGuard)
    }
}

impl Drop for RecursionGuard {
    fn drop(&mut self) {
        RECURSION_DEPTH.with(|d| d.set(d.get() - 1));
    }
}

/// Run one recursion level with room on the stack.
///
/// Rust template frames are substantially larger than Python frames. Grow on
/// this same thread before recursing; the larger red zone also leaves room for
/// context-value cloning between levels. This does not bound unrelated
/// recursive Value clones or drops.
fn grow_stack<T>(render: impl FnOnce() -> T) -> T {
    stacker::maybe_grow(2 * 1024 * 1024, 8 * 1024 * 1024, render)
}

/// Render nodes with an optional template loader for {% include %} support.
///
/// Assignment effects remain visible to following siblings and recursive
/// control-flow bodies. Nodes that introduce a lexical scope push a frame;
/// their local bindings disappear when that frame is popped.
pub fn render_nodes_output<L: TemplateLoader, R: RenderOutput>(
    nodes: &[Node],
    context: &mut Context,
    loader: Option<&L>,
) -> Result<R> {
    if R::TRACKED {
        context.enable_provenance_flatten_tracking();
    }
    let mut output = R::default();
    for node in nodes {
        let child = render_effectful_node_output::<L, R>(node, context, loader)?;
        output.append(&child);
    }
    Ok(output)
}

fn render_effectful_node_output<L: TemplateLoader, R: RenderOutput>(
    node: &Node,
    context: &mut Context,
    loader: Option<&L>,
) -> Result<R> {
    if let Node::Located {
        nodes,
        span,
        source,
        origin,
        registry_namespace,
        lazy_origin,
        lazy_site,
        lazy_text,
    } = node
    {
        let _namespace = crate::registry_scope::NamespaceGuard::enter(*registry_namespace);
        let previous = context.replace_node_identity(Some((source.as_ptr() as usize, span.0)));
        // Inspect syntax against render-owned mutation names before executing
        // the include. This does not resolve selectors or call application code.
        let upward_tainted = R::TRACKED
            && matches!(nodes.first(),
                Some(Node::Include { template, with_vars, .. })
                    if context.lazy_selector_is_tainted(template)
                        || with_vars.iter().any(|(_, expr)| context.lazy_selector_is_tainted(expr))
            );
        let mut rendered = if let (Some(metadata), Node::Text(text)) = (lazy_text, &nodes[0]) {
            crate::model_bindings::record_text(text);
            let mut output = R::source_text(text, metadata);
            if R::TRACKED {
                output.loop_identity(context);
            }
            Ok(output)
        } else {
            render_effectful_node_output::<L, R>(&nodes[0], context, loader)
        };
        if R::TRACKED {
            if let Ok(output) = &mut rendered {
                if lazy_text.is_some() {
                    output.identify(lazy_origin.as_deref().unwrap_or("inline"));
                } else if let Some(site) = lazy_site {
                    let restricted =
                        upward_tainted || site & crate::provenance::LAZY_RESTRICTED_SITE != 0;
                    let scoped = site & crate::provenance::LAZY_SCOPED_SITE != 0;
                    let dynamic = site & crate::provenance::LAZY_DYNAMIC_SITE != 0;
                    let site = site
                        & !(crate::provenance::LAZY_RESTRICTED_SITE
                            | crate::provenance::LAZY_SCOPED_SITE
                            | crate::provenance::LAZY_DYNAMIC_SITE);
                    output.identify(&format!(
                        "{}/{}{}site{site}",
                        lazy_origin.as_deref().unwrap_or("inline"),
                        if restricted {
                            "lazy-denied/"
                        } else if scoped {
                            "lazy-scoped/"
                        } else {
                            ""
                        },
                        if dynamic { "lazy-dynamic/" } else { "" },
                    ));
                }
            }
        }
        context.replace_node_identity(previous);
        return rendered.map_err(|error| {
            error
                .at(Some(*span))
                .with_template_source(source, origin.as_deref().unwrap_or("<unknown source>"))
        });
    }
    if R::TRACKED
        && matches!(
            node,
            Node::CustomTag { .. }
                | Node::BlockCustomTag { .. }
                | Node::RawBlockCustomTag { .. }
                | Node::AssignTag { .. }
        )
    {
        // Tags may execute arbitrary application code even without returning
        // bindings. The deny-only mark persists for this render.
        context.note_lazy_unknown_effect();
    }
    let result = match sibling_updates(node, context, loader)? {
        Some(effect) => {
            for binding in effect.bindings {
                let name = binding.name.clone();
                if binding.upward {
                    context.bind_upward(binding.name, binding.value, binding.safe);
                } else {
                    context.bind(binding.name, binding.value, binding.safe);
                }
                if R::TRACKED {
                    context.note_lazy_sibling_binding(&name);
                    if let Some(capture) = binding.capture {
                        context.mark_captured_literals(&name, capture);
                    }
                }
                if R::TRACKED && binding.literal {
                    context.mark_template_literal(&name);
                }
            }
            Ok(if let Some(capture) = effect.capture {
                R::captured_projection(effect.html, capture)
            } else if effect.literal {
                R::context_literal(effect.html)
            } else {
                effect.html.into()
            })
        }
        None => render_node_output::<L, R>(node, context, loader),
    };
    let literals = context.take_provenance_flatten();
    result.map(|mut output| {
        if R::TRACKED {
            output.flattened_literals(literals);
        }
        output
    })
}

/// Render with one owned context for the complete recursive render.
pub fn render_nodes_with_loader<L: TemplateLoader>(
    nodes: &[Node],
    context: &Context,
    loader: Option<&L>,
) -> Result<String> {
    render_nodes_with_loader_mut(nodes, &mut context.clone(), loader)
}

/// Preserve the public immutable-context entry point.
pub fn render_node_with_loader<L: TemplateLoader>(
    node: &Node,
    context: &Context,
    loader: Option<&L>,
) -> Result<String> {
    render_node_with_loader_mut(node, &mut context.clone(), loader)
}

/// The context updates a node contributes to the siblings that FOLLOW it, or
/// `None` for a node that renders normally.
///
/// One definition for all three sibling-aware loops — `render_nodes_with_loader_mut`,
/// `render_nodes_collecting`, `render_nodes_partial` — which carried three
/// hand-copied `Node::AssignTag` arms before #2355. Adding a second kind of
/// context-mutating node would have made that four copies of two arms each, so
/// the copies are retired rather than extended (CLAUDE.md #1646).
///
/// `Some(effect)` carries the bindings AND the HTML the node emits. For
/// Django's assignment tags and `{% … as var %}` the HTML is empty; a bridged
/// library tag (#2547) may do both — `{% counter %}` emits, `{% one_param 37
/// as out %}` binds, and Django's own node decides which — so the effect
/// carries both rather than the call sites assuming "binds ⇒ silent". The
/// same is true of a non-silent `{% cycle … as name %}` (#2556), which
/// Django renders AND binds in one `CycleNode.render`: the call sites push
/// `effect.html` where they would have rendered the node, so the advance
/// happens ONCE per render and the bound value is the emitted value.
fn sibling_updates<L: TemplateLoader>(
    node: &Node,
    context: &mut Context,
    loader: Option<&L>,
) -> Result<Option<SiblingEffect>> {
    match node {
        // A bridged Django library tag that declared `RETURNS_BINDINGS`
        // (#2547). Both arms below call the SAME helper the standalone
        // `render_node_with_loader_mut` arms call — the helper decides between
        // the bindings-returning and the plain registry call, so a
        // library tag renders identically whether or not it has a sibling
        // to hand its bindings to.
        Node::CustomTag { name, args } if crate::registry::tag_handler_returns_bindings(name) => {
            let (html, bindings) = call_custom_tag(name, args, context)?;
            Ok(Some(SiblingEffect {
                html,
                bindings,
                literal: false,
                capture: None,
            }))
        }
        Node::BlockCustomTag {
            name,
            args,
            children,
        } if crate::registry::block_handler_returns_bindings(name) => {
            let (html, bindings) = call_block_custom_tag(name, args, children, context, loader)?;
            Ok(Some(SiblingEffect {
                html,
                bindings,
                literal: false,
                capture: None,
            }))
        }
        Node::RawBlockCustomTag { name, args, body } => {
            // Every raw-block handler declares RETURNS_BINDINGS by
            // construction (the kind exists for the #2547 bridge), so there
            // is no non-bindings twin to shadow this arm (#2129).
            let (html, bindings) = call_raw_block_tag(name, args, body, context)?;
            Ok(Some(SiblingEffect {
                html,
                bindings,
                literal: false,
                capture: None,
            }))
        }
        Node::AssignTag { name, args } => {
            // Resolve variable references in args, mirroring only the JSON
            // *encoding* of `Node::CustomTag` (structured list/object values
            // survive as JSON instead of collapsing to "[List]"). NB: the
            // *resolution mechanism* is not identical — `CustomTag` uses
            // `get_value` (filter-aware, e.g. `x|upper`), whereas
            // `resolve_tag_arg` uses `resolve_tag_operand`. Keyword/name
            // operands the handler declares literal (RESOLVE_ARG_POSITIONS)
            // are passed raw (#2041).
            let resolved_args = plain_args(resolve_assign_tag_args(name, args, context));
            context.take_provenance_flatten();
            // #2710: through the ONE bridge, so a deferred `block.super` is
            // materialised for the flat map Python resolves against.
            let context_map = bridged_context_map(context)?;
            // Forward the raw-Python sidecar so assign handlers can reach
            // Python-only context (request, view) the same way
            // `Node::CustomTag` handlers do (#1167).
            let raw_py = context.render_raw_py_objects();
            let _bindings = crate::model_bindings::Suppress::begin();
            let updates = crate::registry::call_assign_handler_with_py_sidecar(
                name,
                &resolved_args,
                &context_map,
                raw_py.as_deref(),
            )
            .map_err(|e| handler_call_error("Assign tag", name, e))?;
            Ok(Some(SiblingEffect::silent(
                updates
                    .into_iter()
                    .map(|(name, value)| SiblingBinding {
                        literal: false,
                        capture: None,
                        upward: false,
                        name,
                        value,
                        safe: false,
                    })
                    .collect(),
            )))
        }
        // `{% widthratio a b c as name %}` and `{% firstof a b as name %}`
        // (#2355). Django binds the SAME string it would otherwise have
        // rendered — already escaped, for `firstof` — so the two forms cannot
        // disagree about the value, and the computation is the one function
        // the render arm calls.
        Node::WidthRatio {
            value,
            max_value,
            max_width,
            asvar: Some(name),
        } => Ok(Some(SiblingEffect::silent(vec![SiblingBinding {
            literal: false,
            capture: None,
            upward: false,
            name: name.clone(),
            value: Value::String(width_ratio(value, max_value, max_width, context)?),
            // Django binds `str(round(...))` — a PLAIN `str`, not a
            // `SafeString`. Measured, and it differs from `firstof` below.
            safe: false,
        }]))),
        Node::FirstOf {
            args,
            asvar: Some(name),
        } => {
            let (value, literal, capture) = first_of(args, context)?;
            let value = value.unwrap_or_else(|| Value::String(String::new()));
            let safe = value.is_safe_string();
            Ok(Some(SiblingEffect::silent(vec![SiblingBinding {
                literal,
                capture,
                upward: false,
                name: name.clone(),
                value,
                safe,
            }])))
        }
        // `{% cycle … as name [silent] %}` (#2556): `CycleNode.render` does
        // `context.set_upward(name, value)` and then returns either `""`
        // (`silent`) or `render_value_in_context(value)`. One advance serves
        // both, which is why this is a sibling update and not a render arm
        // with a second advance — `{% cycle 'a' 'b' as x %}{{ x }}` is `aa`.
        // The bound value is the RESOLVED value with its runtime safety, so
        // `{{ x }}` escapes it exactly as Django does (`cycle26`, `cycle28`).
        Node::Cycle {
            values,
            name: Some(name),
            silent,
            id,
            ..
        } => {
            let (value, runtime_safe, literal, capture) = cycle_step(values, id, context)?;
            let html = if *silent {
                String::new()
            } else {
                cycle_emit(&value, runtime_safe, context.autoescape())
            };
            let bound = if matches!(value, Value::Missing) {
                // Django's `string_if_invalid`, bound as a plain `str`.
                Value::String(String::new())
            } else {
                value
            };
            Ok(Some(SiblingEffect {
                html,
                literal,
                capture: if *silent { None } else { capture.clone() },
                bindings: vec![SiblingBinding {
                    literal,
                    capture,
                    upward: true,
                    name: name.clone(),
                    value: bound,
                    safe: runtime_safe,
                }],
            }))
        }
        _ => Ok(None),
    }
}

// These built-ins can read locale, time, translations or formatting policy.
// Custom filters can return arbitrary bytes. Both remain nonliteral.
fn literal_filter(name: &str) -> bool {
    crate::filter_arity::builtin_arity(name).is_some()
        && !matches!(
            name,
            "date"
                | "time"
                | "timesince"
                | "timeuntil"
                | "floatformat"
                | "filesizeformat"
                | "yesno"
                | "truncatechars"
                | "truncatechars_html"
                | "truncatewords"
                | "truncatewords_html"
        )
}

// Replay is a deliberately small allow-list, separate from literal-expression
// evaluation. These text transforms do not select fallback bytes from input
// truthiness, consult locale/i18n, or introduce value arguments into the literal
// run. Spaceless is handled by its node arm using the same transform on both runs.
fn replayable_filter(name: &str, arg: Option<&str>, context: &Context) -> bool {
    matches!(
        name,
        "lower"
            | "upper"
            | "title"
            | "capfirst"
            | "cut"
            | "escape"
            | "force_escape"
            | "linebreaksbr"
    ) && arg.is_none_or(|arg| expression_is_literal(arg, context))
}

// Escaping a capture's authored opener can relax its hiding context. The
// literal projection must still receive the page escape policy, but cannot
// authorize later containers solely because that opener became escaped text.
#[cfg(feature = "liveview")]
fn escaping_erases_hiding_context(literal: &str) -> bool {
    if !literal.contains('<') {
        return false;
    }
    let probe = format!("{literal}<div dj-view=\"djust.provenance.Probe\" dj-lazy></div>");
    djust_vdom::lazy_provenance::lazy_elements(&probe, &[(literal.len(), probe.len())]).is_empty()
}

#[cfg(not(feature = "liveview"))]
fn escaping_erases_hiding_context(_literal: &str) -> bool {
    false
}

fn literal_run(literals: Vec<LiteralOutput>) -> LiteralOutput {
    let mut out = crate::provenance::Rendered::default();
    out.flattened_literals(literals);
    out.into_authored_output().3
}

fn filters_are_literal(specs: &[(String, Option<String>)], context: &Context) -> bool {
    specs.iter().all(|(name, arg)| {
        literal_filter(name)
            && arg
                .as_ref()
                .is_none_or(|arg| expression_is_literal(arg, context))
    })
}

/// Snapshot projection for a resolved capture, removing resolver notifications
/// before any intervening body node can consume them. No bytes are emitted here.
fn captured_expression(expr: &str, context: &Context) -> Option<LiteralOutput> {
    let pending = context.take_provenance_flatten();
    if !pending.is_empty() {
        return Some(literal_run(pending));
    }
    let base = crate::filter_lexer::split_pipes(expr)
        .first()
        .copied()
        .unwrap_or(expr)
        .trim();
    context.captured_literals(base)
}

fn expression_is_literal(expr: &str, context: &Context) -> bool {
    let parts = crate::filter_lexer::split_pipes(expr);
    let head = parts[0].trim();
    // Tag operands consult the value stack before their literal recognizer.
    // Classify the actual source, including unusually named shadowing keys.
    (if context.get(head).is_some() {
        context.is_template_literal(head)
    } else {
        !head.starts_with("_(") && django_literal(head).is_some()
    }) && parts[1..].iter().all(|spec| {
        crate::filter_lexer::split_filter_spec(spec, expr).is_ok_and(|(name, arg)| {
            literal_filter(name) && arg.is_none_or(|arg| expression_is_literal(arg, context))
        })
    })
}

/// Advance a `{% cycle %}` node's per-render iterator ONCE and resolve the
/// value it lands on (#2556) — Django's `next(cycle_iter).resolve(context)`.
///
/// The ONE place a cycle advances; both the render arm (unnamed cycles) and
/// the sibling-update arm (`as name`) call it, so there is no second
/// counter to drift from this one. Resolution is `ignore_failures`
/// (Django compiles each operand with `compile_filter` and a missing
/// variable is `string_if_invalid`, not an error), and the runtime-safe
/// flag rides along for the emit (#1672).
fn cycle_step(
    values: &[String],
    id: &str,
    context: &Context,
) -> Result<(Value, bool, bool, Option<LiteralOutput>)> {
    if values.is_empty() {
        return Ok((Value::Missing, false, true, None));
    }
    let idx = context.cycle_advance(id) % values.len();
    let expr = values[idx].trim();
    let (value, safe) = get_value_safe_ignoring_failures(expr, context)?;
    Ok((
        value,
        safe,
        expression_is_literal(expr, context),
        captured_expression(expr, context),
    ))
}

/// Resolve an `{% extends %}` filter expression against the render context.
///
/// Parent selection uses strict FilterExpression resolution and rejects falsy
/// results before invoking the loader, as Django's ExtendsNode does.
pub(crate) fn resolve_extends_operand(token: &str, context: &Context) -> Result<Value> {
    let (mut value, _) = get_value_safe(token, context)?;
    context.take_provenance_flatten();
    if matches!(value, Value::Missing) {
        value = Value::String(context.string_if_invalid_for(token).unwrap_or_default());
    }
    if !value.is_truthy() {
        let mut message = format!(
            "Invalid template name in 'extends' tag: {}.",
            value.py_repr()
        );
        let parts = crate::filter_lexer::split_pipes(token);
        let head = parts[0].trim();
        let constant = is_quoted_literal(head) || (head.starts_with("_(") && head.ends_with(')'));
        if parts.len() > 1 || !constant {
            message.push_str(&format!(" Got this from the '{}' variable.", token));
        }
        return Err(crate::registry::library_syntax_error(&message));
    }
    Ok(value)
}

/// Retain only live render-capable objects; strings still use the loader.
fn template_object(value: &Value) -> Result<Option<std::sync::Arc<Py<PyAny>>>> {
    let Value::Encoded(encoded) = value else {
        return Ok(None);
    };
    let Some(handle) = &encoded.live else {
        return Ok(None);
    };
    Python::attach(|py| match handle.bind(py).getattr("render") {
        Ok(render) if render.is_callable() => Ok(Some(handle.clone())),
        Ok(_) => Ok(None),
        Err(error) if error.is_instance_of::<pyo3::exceptions::PyAttributeError>(py) => Ok(None),
        Err(error) => Err(DjangoRustError::PythonException(error)),
    })
}

type CompiledOperand = (
    String,
    Option<String>,
    String,
    Option<Py<crate::CompiledTemplate>>,
);

pub(crate) fn compiled_template_operand(value: &Value) -> Result<Option<CompiledOperand>> {
    let Some(handle) = template_object(value)? else {
        return Ok(None);
    };
    Python::attach(|py| {
        py.import("djust.template.operands")?
            .getattr("template_source")?
            .call1((handle.bind(py),))?
            .extract()
    })
    .map_err(DjangoRustError::PythonException)
}

/// Python template objects execute their actual nodes and render method, so
/// source parsing cannot prove they are safe. Accept only verified built-in output nodes.
fn dynamic_template_object_is_safe(handle: &Py<PyAny>) -> Result<bool> {
    Python::attach(|py| {
        py.import("djust.template.operands")?
            .getattr("is_safe_dynamic_template_object")?
            .call1((handle.bind(py),))?
            .extract()
    })
    .map_err(DjangoRustError::PythonException)
}

fn render_template_object(handle: &Py<PyAny>, context: &Context) -> Result<String> {
    // #2710: through the ONE bridge, so a deferred `block.super` is
    // materialised for the flat map Python resolves against.
    let context_map = bridged_context_map(context)?;
    Python::attach(|py| {
        let raw = context.render_raw_py_objects();
        let data = crate::registry::build_py_context(py, &context_map, raw.as_deref())
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;
        py.import("djust.template.operands")?
            .getattr("render_template_object")?
            .call1((handle.bind(py), data, context.autoescape()))?
            .extract()
    })
    .map_err(DjangoRustError::PythonException)
}

/// Is this template-name token a QUOTED literal rather than a variable?
///
/// Django decides this in `Variable.__init__` at compile time; here it is the
/// same one-line rule — matching quotes on both ends, and at least two
/// characters so a lone `"` is not read as an empty literal.
fn is_quoted_literal(token: &str) -> bool {
    let t = token.trim();
    let bytes = t.as_bytes();
    bytes.len() >= 2
        && ((bytes[0] == b'"' && bytes[bytes.len() - 1] == b'"')
            || (bytes[0] == b'\'' && bytes[bytes.len() - 1] == b'\''))
}

/// A comparison key for one `{% ifchanged %}` operand, under PYTHON's
/// equality rather than Rust's.
///
/// Django compares the resolved objects with `!=`, so the key has to agree
/// with Python on the cross-type cases, and Python's numeric tower is the one
/// that bites: `0 == False` and `1 == True` and `1 == 1.0` are all true, while
/// `1 == "1"` and `0 == ""` and `None == False` are all false. A plain `{:?}`
/// of the `Value` gets the string cases right and every numeric case wrong —
/// the randomized differential in `python/tests/test_ifchanged_2517.py` found
/// exactly that within sixty seeds.
///
/// So: bools fold into the number bucket, integers and floats share one
/// numeric spelling, and strings / none / containers each get a bucket no
/// number can land in.
fn ifchanged_key(value: &Value) -> String {
    match value {
        // `Missing` is a `VariableDoesNotExist` under `ignore_failures`,
        // which Django compares as `None`.
        Value::Missing | Value::None => "n".to_string(),
        // One numeric spelling for all three, through the APPROVED float
        // repr — Rust's `{}` is the #2258/#2270 defect (the float-sink guard
        // in `filters.rs` fails the build on a new `RUST_DISPLAY` sink, and
        // it caught this line's first version). It matters here and not only
        // as hygiene: two Python-equal floats must produce one key.
        // Bools and integers are EXACT: `0 == False` and `1 == True` in
        // Python, but `i64 as f64` silently loses precision past 2^53, which
        // made two distinct snowflake-style ids compare equal. Integers keep
        // their exact decimal spelling and bools map onto 0/1.
        Value::Bool(b) => format!("#{}", if *b { 1 } else { 0 }),
        Value::Integer(i) => format!("#{i}"),
        Value::Float(f) => numeric_key(*f),
        // A DECIMAL (and every other `numbers.Number` the sidecar encodes)
        // arrives here as `Encoded` carrying its `EqClass`. Keying it by that
        // real component is what makes `Decimal("1")`, `1` and `Decimal("1.0")`
        // ONE value, as Python's `==` does — without it a `{% ifchanged
        // item.price %}` over a `DecimalField`, the archetypal use of the tag,
        // reported every row as changed. A COMPLEX number (non-zero `imag`)
        // is not equal to any real, so it keeps its own key.
        Value::Encoded(e) => match e.eq_class {
            Some(EqClass::Number { real, imag: 0.0 }) => numeric_key(real),
            Some(EqClass::Number { real, imag }) => {
                format!("#c{}:{}", python_float_repr(real), python_float_repr(imag))
            }
            // #2899: a carried mapping is keyed by its `repr` — two equal
            // mappings share one, so `{% ifchanged row.meta %}` over rows
            // holding equal `OrderedDict`s reports no change, as Python's
            // `==` would. (Two distinct empty `dict_values` are the case that
            // keeps `None` off this branch; a mapping's repr IS its items.)
            Some(EqClass::Mapping) => format!("m{}", e.repr),
            _ => format!("o{value:?}"),
        },
        // A `Decimal` is a `numbers.Number`, so Python compares it BY VALUE
        // against ints and floats: `Decimal("1") == 1 == Decimal("1.0")` and
        // `Decimal("2.50") == 2.5` are all true. Keying it by its decimal TEXT
        // made each spelling its own value, so `{% ifchanged item.price %}`
        // over a `DecimalField` — the archetypal use of the tag — reported
        // every row as changed. Parsed to the shared numeric key; an
        // unparseable spelling (`NaN`, `Infinity`) falls back to the text.
        Value::Decimal(text) => match text.parse::<f64>() {
            Ok(f) => numeric_key(f),
            Err(_) => format!("d{text}"),
        },
        Value::String(s) | Value::SafeString(s) | Value::ModelName(s, _) => format!("s{s}"),
        other => format!("o{other:?}"),
    }
}

/// The numeric half of [`ifchanged_key`]: one spelling per Python numeric
/// value, or `None` for NaN.
///
/// An integral float shares the integer spelling because `1 == 1.0`, and
/// `-0.0` normalises onto `0` because `-0.0 == 0`. Integers keep their EXACT
/// decimal spelling rather than going through `f64` — past 2^53 that cast
/// silently collapses distinct ids onto one key, which reported two different
/// snowflake ids as unchanged.
///
/// NaN returns `None`: it is the one value Python says is never equal to
/// itself, so no key can represent it and the caller treats it as always
/// changed.
fn numeric_key(f: f64) -> String {
    // NaN gets ONE key, so two NaNs compare equal here.
    //
    // That looks wrong against `nan != nan` and it is what Django does: the
    // operand form compares a LIST of resolved values, and Python's list
    // comparison short-circuits on identity before calling `==`, so a repeated
    // NaN reads as unchanged. Measured against Django across `[nan, nan]`,
    // `[5, nan, 5]` and `[nan, nan, 1]` — all three agree with this key and
    // disagreed with a "never equal" NaN, which skipped the state store and
    // left a stale key alive past the NaN.
    if f.is_nan() {
        return "#nan".to_string();
    }
    if f == 0.0 {
        return "#0".to_string();
    }
    if f.fract() == 0.0 && f.abs() < 9.007_199_254_740_992e15 {
        return format!("#{}", f as i64);
    }
    format!("#{}", python_float_repr(f))
}

/// The parsed filter specs of a `{% filter %}` block, back as the `f1|f2:arg`
/// text `get_value_safe` lexes — the specs kept their argument quotes at
/// parse time, so the round trip is exact (a `cut:"a|b"` stays one filter).
fn format_filter_chain(filters: &[(String, Option<String>)]) -> String {
    filters
        .iter()
        .map(|(name, arg)| match arg {
            Some(arg) => format!("{name}:{arg}"),
            None => name.clone(),
        })
        .collect::<Vec<_>>()
        .join("|")
}

/// `render_value_in_context` for a cycle value: raw when the LAST filter
/// produced a genuine `SafeString`, escaped otherwise; a missing operand
/// renders nothing (#2355).
///
/// `autoescape` is Django's `if context.autoescape:` guard in
/// `render_value_in_context` (#2556, `cycle27`) — under
/// `{% autoescape off %}` the value is emitted raw. The ONE cycle emit, so
/// both the render arm and the `as name` sibling arm get the same decision
/// (#1646).
fn cycle_emit(value: &Value, runtime_safe: bool, autoescape: bool) -> String {
    if matches!(value, Value::Missing) {
        String::new()
    } else if runtime_safe || value.string_conversion_is_safe() || !autoescape {
        value.to_string()
    } else {
        filters::html_escape(&value.to_string())
    }
}

/// One name a context-mutating node binds for the siblings that follow it.
struct SiblingBinding {
    literal: bool,
    capture: Option<LiteralOutput>,
    upward: bool,
    name: String,
    value: Value,
    /// Django bound a `SafeString` here, so `{{ name }}` must not re-escape.
    safe: bool,
}

/// What a sibling-aware node contributes: the HTML it emits and the names it
/// binds for the siblings that follow it (#2547).
struct SiblingEffect {
    literal: bool,
    capture: Option<LiteralOutput>,
    html: String,
    bindings: Vec<SiblingBinding>,
}

impl SiblingEffect {
    /// Binds and emits nothing — Django's assignment tags and `{% … as var %}`.
    fn silent(bindings: Vec<SiblingBinding>) -> Self {
        Self {
            html: String::new(),
            literal: false,
            capture: None,
            bindings,
        }
    }
}

/// Call the inline handler for a [`Node::CustomTag`] — the ONE site that
/// resolves its args and picks the registry call (#2547).
///
/// A handler that declared `RETURNS_BINDINGS` (a bridged Django library tag)
/// is called through the bindings-returning entry, whose Python exceptions
/// cross WHOLE; every other handler takes the historical path, bytes
/// unchanged. Both `render_node_with_loader_mut`'s standalone arm and
/// `sibling_updates`' binding arm come through here, so the two cannot
/// resolve an argument differently (#1646).
fn call_custom_tag(
    name: &str,
    args: &[String],
    context: &Context,
) -> Result<(String, Vec<SiblingBinding>)> {
    // Whatever the handler renders is not template text of this render.
    let _bindings = crate::model_bindings::Suppress::begin();
    // Resolve any variable references in args. Scalars inline; lists and
    // objects are JSON-encoded through the shared `value_to_arg_string`
    // (#1646, #2042). This path keeps its own filter-aware `get_value`
    // resolver (e.g. `x|upper`), unlike the plain-context-lookup
    // `resolve_tag_arg` shared by AssignTag / BlockCustomTag. A handler may
    // DECLARE `RESOLVE_ARG_POSITIONS` and take some positions as literal
    // TOKENS instead (#2423); both rules apply, in that order, through
    // `resolve_custom_tag_args`.
    let resolved_args = resolve_custom_tag_args(name, args, context);
    context.take_provenance_flatten();
    let raw_py = context.render_raw_py_objects();
    let returns_bindings = crate::registry::tag_handler_returns_bindings(name);
    if returns_bindings && !context.block_super_is_armed() {
        // #2914: the live frames, memoised per frame version. Gated on the
        // SAME condition as `bridged_context_map`'s own fast path (#2710): an
        // armed `block.super` swaps `block` for a lazy object (#2918), which
        // only the flattened map below carries.
        let (html, bindings) = crate::registry::call_handler_with_bindings(
            name,
            &resolved_args,
            crate::registry::ContextSource::Live(context),
            raw_py.as_deref(),
            &context.safe_key_paths(),
            context.autoescape(),
        )?;
        return Ok((html, bindings.into_iter().map(sibling_binding).collect()));
    }
    let mut context_map = bridged_context_map(context)?;
    if !returns_bindings && crate::registry::tag_handler_wants_typed_args(name) {
        let only = crate::registry::tag_handler_typed_standins_only(name);
        add_typed_operands(&mut context_map, args, context, only);
    }
    if returns_bindings {
        let (html, bindings) = crate::registry::call_handler_with_bindings(
            name,
            &resolved_args,
            crate::registry::ContextSource::Flat(&context_map),
            raw_py.as_deref(),
            &context.safe_key_paths(),
            context.autoescape(),
        )?;
        return Ok((html, bindings.into_iter().map(sibling_binding).collect()));
    }
    let html = crate::registry::call_handler_with_py_sidecar(
        name,
        &resolved_args,
        &context_map,
        raw_py.as_deref(),
        context.autoescape(),
    )
    .map_err(|e| handler_call_error("Custom tag", name, e))?;
    Ok((html, Vec::new()))
}

/// The context key under which a handler that declares `TYPED_ARGS` receives its operands as
/// typed Python values (#3756). Leading underscores: Django's own variable syntax refuses such a
/// name, so no template can spell it, and `python/djust/components/rust_handlers.py`
/// (`TYPED_ARGS_KEY`) is the one reader.
///
/// The key is RESERVED (#3773): it is the engine's, never the application's. A context key of this
/// name (a top-level dict key in the view's context, or a raw-Python sidecar object) is removed
/// before any handler is called, at [`bridged_context_map`] for the flat map and at
/// `registry::build_py_context` / `build_py_context_memo` for the sidecar and the live frames, and
/// only [`call_custom_tag`] puts the key back, from [`typed_operands`]. Without the removal, a
/// template whose operands are all literals produces an empty `typed_operands`, nothing is
/// inserted, and the application's value would stand in for the engine's.
pub(crate) const TYPED_ARGS_KEY: &str = "__djust_typed_args__";

/// Fold a `TYPED_ARGS` handler's operands into the context map it is called with, under
/// [`TYPED_ARGS_KEY`] (#3756). The ONE site that does it for the inline tag
/// ([`call_custom_tag`]) and the block tag ([`call_block_custom_tag`], #3768), so the two
/// cannot resolve an operand differently (#1646).
fn add_typed_operands(
    context_map: &mut BridgedContextMap,
    args: &[String],
    context: &Context,
    standins_only: bool,
) {
    let typed = typed_operands(args, context, standins_only);
    if !typed.is_empty() {
        // PROVENANCE (provenance_flatten_site_inventory): the operands of a tag
        // are folded into the handler's context; the handler's output returns as a plain,
        // never-authored `String`. See `typed_operands` for the full classification.
        context_map
            .map
            .insert(TYPED_ARGS_KEY.to_string(), Value::Object(Box::new(typed)));
    }
}

/// Each `key=<expression>` operand of an inline tag, resolved to a [`Value`] through
/// [`get_value`] and keyed by `key` (#3756).
///
/// This is the resolution `{{ <expression> }}` performs, filters included, and it is the point of
/// the channel: [`Context::resolve`] re-protects every segment of a dotted path
/// (`protect_sidecar`), so `data=form.instance.password` is the same refusal here as in
/// `{{ form.instance.password }}`. A handler that resolved the path itself over the raw objects (the
/// `{% load %}` bridge) would have no floor. Quoted literals are skipped: the handler already
/// reads them from its string arguments, and a literal has no type to recover. An operand that
/// does not resolve (`Missing`, or an error) is skipped as well, so the handler falls back to its
/// string argument exactly as before.
///
/// The values cross as typed Python objects through `value_into_handler_pyobject`: a `datetime`
/// as the `datetime`, a `Decimal` as the `Decimal`, a carried object as its floor-protected live
/// handle or its `TemplateObject`.
fn typed_operands(
    args: &[String],
    context: &Context,
    standins_only: bool,
) -> indexmap::IndexMap<djust_core::ObjectKey, Value> {
    let mut typed = indexmap::IndexMap::new();
    for arg in args {
        let Some((key, expr)) = arg.split_once('=') else {
            continue;
        };
        let (key, expr) = (key.trim(), expr.trim());
        if key.is_empty() || expr.is_empty() || strip_quotes(expr).is_some() {
            continue;
        }
        // `get_value_safe`, not `get_value`: the second discards the runtime-safe flag, so
        // `data=p` for a `p` bound by `{% with p=x|safe %}` (or a `mark_safe`d context value)
        // reached the handler as a plain `str` and was escaped where Django hands the tag the
        // `SafeString` and leaves it raw. Over-escaping, not a leak, and a byte difference from
        // Django. The narrowing is `tag_arg`'s: only a STRING can be `SafeData`.
        if let Ok((value, safe)) = get_value_safe(expr, context) {
            let value = match value {
                Value::String(text) if safe => Value::SafeString(text),
                other => other,
            };
            // `standins_only` (#3768): a handler that reads only the operands its string argument
            // does not carry EXACTLY. A list, a dict or a dict view is left out: the string
            // argument carries it in full as JSON, and a large one is not materialised a second
            // time as Python objects for nothing. Everything else is handed over. A tuple and an
            // object (a `UUID`, a `Path`) lose their type in the text, a namedtuple too (#3849:
            // the JSON list `[1, 2]` where Django's tag prints `P(x=1, y=2)`), and so does a
            // STRING (#3883): the text `false`, `007` or `"x"` cannot say it was a string, and a
            // handler that reads it as source text turns it into `False`, `7` or `x`, or looks it
            // up as a variable name (#3882). A scalar costs one small object.
            // A list, dict or dict view that HOLDS a member its JSON text loses is handed over
            // too (#3895): see `text_loses_a_member`, which also counts a dict key that is not
            // text (`{1: "a"}`) as a loss. Only then: the common list costs one walk, no objects.
            if standins_only
                && matches!(
                    value,
                    Value::List(_) | Value::Object(_) | Value::DictView { .. }
                )
                && !text_loses_a_member(&value)
            {
                continue;
            }
            if !matches!(value, Value::Missing) {
                // PROVENANCE: this folds a resolved operand into the object the handler is
                // handed; it is not a rendered-output conversion. The handler's OUTPUT comes
                // back as a plain `String` (`Ok((html).into())` in the `CustomTag` arm), never
                // authored, so no authority is minted or dropped here, and the literal records
                // this resolution leaves pending are discarded below exactly as
                // `call_custom_tag` discards them after `resolve_custom_tag_args` (fail closed).
                typed.insert(djust_core::ObjectKey::from(key), value);
            }
        }
    }
    context.take_provenance_flatten();
    typed
}

/// Does a list or dict operand hold a member that its JSON text (the handler's string argument,
/// [`value_to_arg_string`]) cannot carry? (#3895)
///
/// A handler that reads lists from that text (`data_table`'s `rows` and `columns`) sees a
/// different value from the one the Python tag is given:
///
/// * a `SafeString` arrives as a plain string, so a developer's `mark_safe` cell was escaped;
/// * a `NaN` or infinite float arrives as `null` (JSON has no such number);
/// * a namedtuple arrives as a list, and a live object (a plain object, a callable) as its `str()`;
/// * a dict key that is not text arrives as text, so `{1: "a", "1": "b"}` loses one of the two.
///
/// For such an operand the standins-only channel hands the value over as well, and the handler
/// takes back only what the text lost. A list of plain data (the common case) still crosses only
/// as text: this walk reads the variants and builds nothing. A temporal value (a `datetime` in a
/// row) is not counted: its text is what the handler has always read.
fn text_loses_a_member(value: &Value) -> bool {
    let mut pending: Vec<&Value> = match value {
        Value::List(_) | Value::Object(_) | Value::DictView { .. } => vec![value],
        _ => return false,
    };
    while let Some(member) = pending.pop() {
        match member {
            Value::SafeString(_) | Value::NamedTuple { .. } => return true,
            Value::Float(f) if !f.is_finite() => return true,
            Value::Encoded(e) if e.live.is_some() && e.temporal_kind().is_none() => return true,
            Value::List(items) | Value::Tuple(items) | Value::DictView { items, .. } => {
                pending.extend(items.iter());
            }
            // A key that is not text (`{1: "a"}`) is text in JSON, where `1` and `"1"` are the
            // same key: the handler must read the keys as they are (#3895).
            Value::Object(map) => {
                if map.keys().any(|key| key.as_str().is_none()) {
                    return true;
                }
                pending.extend(map.values());
            }
            _ => {}
        }
    }
    false
}

/// Attribute a registry call's failure to its tag — unless it is the
/// handler's own Python exception, which crosses WHOLE (#2563).
///
/// The ONE mapping for the three sidecar call sites (custom, block, assign —
/// #1646). A registry-side failure (no handler, a non-string return, a
/// context that would not convert) is an ENGINE error and keeps the
/// `"<kind> '<name>' error: …"` prefix `DjustTemplate.render` reads for its
/// hint. A `DjangoRustError::PythonException` is the project's own exception
/// — `NoReverseMatch`, `PermissionDenied`, a library's `RuntimeError` — and
/// wrapping it would flatten the type Django's callers dispatch on; it is
/// passed through untouched, as `call_handler_with_bindings` already did.
fn handler_call_error(kind: &str, name: &str, err: DjangoRustError) -> DjangoRustError {
    match err {
        DjangoRustError::PythonException(_) => err,
        other => DjangoRustError::TemplateError(format!("{kind} '{name}' error: {other}")),
    }
}

/// Resolve a [`Node::BlockCustomTag`]'s args, honouring the handler's
/// declared `RESOLVE_ARG_POSITIONS` policy (#2547).
///
/// The block twin of [`resolve_custom_tag_args`]. Until #2547 the block
/// registry resolved EVERY position unconditionally — the #1646 drift that
/// handed a bridged `{% div id=name %}` Django's parser the resolved VALUE of
/// `name`. A passthrough position is `TagArg::plain(token)` — no `SafeData`
/// grant, for the reason `resolve_custom_tag_args` documents at length (a
/// token is a NAME the handler will resolve, not bytes bound for the page).
/// Every block handler djust ships declares no policy → resolve all →
/// bytes unchanged.
fn resolve_block_tag_args(name: &str, args: &[String], context: &Context) -> Vec<TagArg> {
    let resolve_positions = crate::registry::block_handler_resolve_positions(name);
    args.iter()
        .enumerate()
        .map(|(position, arg)| {
            if resolve_positions
                .as_ref()
                .is_some_and(|declared| !declared.contains(&position))
            {
                return TagArg::plain(arg.clone());
            }
            // Through the SAME shared helper as `Node::AssignTag`, which
            // JSON-encodes structured values (#2042).
            TagArg::plain(resolve_tag_arg(arg, context))
        })
        .collect()
}

/// Render a [`Node::BlockCustomTag`]'s body and call its handler — the ONE
/// site for both the standalone arm and `sibling_updates` (#2547).
///
/// The body is rendered FIRST, which is what every wrapper handler wants and
/// what `{% cache %}` cannot live with — a handler declaring `LAZY_BODY` takes
/// the two-phase path instead and may decline the render outright (#2658; see
/// [`crate::registry::read_lazy_body`]).
fn call_block_custom_tag<L: TemplateLoader>(
    name: &str,
    args: &[String],
    children: &[Node],
    context: &mut Context,
    loader: Option<&L>,
) -> Result<(String, Vec<SiblingBinding>)> {
    // The handler decides what of its body reaches the page (a permission
    // gate may drop it), so the body's dj-model bindings are not granted
    // unless the handler declares it always emits the body (`EMITS_BODY`).
    let _bindings = (!crate::registry::block_handler_emits_body(name))
        .then(crate::model_bindings::Suppress::begin);
    if crate::registry::block_handler_lazy_body(name) {
        return call_lazy_body_block_tag(name, args, children, context, loader);
    }
    // Render children first to get block content
    let content = render_nodes_with_loader_mut(children, context, loader)?;
    let body_literals = context.take_provenance_flatten();
    let resolved_args = resolve_block_tag_args(name, args, context);
    context.take_provenance_flatten();
    // #2710: through the ONE bridge, so a deferred `block.super` is
    // materialised for the flat map Python resolves against.
    let mut context_map = bridged_context_map(context)?;
    // A block handler that declared `TYPED_ARGS` is handed its operands as typed values, as an
    // inline one is (#3768): the same helper, after the body is rendered and the args resolved.
    if crate::registry::block_handler_wants_typed_args(name) {
        let only = crate::registry::block_handler_typed_standins_only(name);
        add_typed_operands(&mut context_map, args, context, only);
    }
    // Forward raw-Python sidecar so block handlers can reach Python-only
    // context (request, view) the same way ``Node::CustomTag`` handlers do
    // (#1167).
    let raw_py = context.render_raw_py_objects();
    if crate::registry::block_handler_returns_bindings(name) {
        let (html, bindings) = crate::registry::call_block_handler_with_bindings(
            name,
            &resolved_args,
            &content,
            &context_map,
            raw_py.as_deref(),
            &context.safe_key_paths(),
            context.autoescape(),
        )?;
        context.restore_provenance_literals(if html == content {
            body_literals
        } else {
            vec![LiteralOutput {
                html: None,
                blank_html: None,
                blank_openings: Vec::new(),
                openings: Vec::new(),
                blocked: false,
            }]
        });
        return Ok((html, bindings.into_iter().map(sibling_binding).collect()));
    }
    let html = crate::registry::call_block_handler_with_py_sidecar(
        name,
        &resolved_args,
        &content,
        &context_map,
        raw_py.as_deref(),
        context.autoescape(),
    )
    .map_err(|e| handler_call_error("Block tag", name, e))?;
    context.restore_provenance_literals(if html == content {
        body_literals
    } else {
        vec![LiteralOutput {
            html: None,
            blank_html: None,
            blank_openings: Vec::new(),
            openings: Vec::new(),
            blocked: false,
        }]
    });
    Ok((html, Vec::new()))
}

/// The two-phase arm of [`call_block_custom_tag`] for a `LAZY_BODY` handler
/// (#2658).
///
/// `before_body` is asked FIRST, with the args resolved and the context
/// snapshotted but the children untouched. `Some(html)` ends it — the body is
/// never rendered, which is the whole point: `{% cache %}` on a hit stops
/// paying for the fragment it is caching, and a body with side effects (a
/// `{% cycle %}`, an `as`-binding, a lazily-evaluated queryset) stops running,
/// exactly as it stops running inside Django's `CacheNode`.
///
/// Resolving the args before the body is a DIFFERENCE from the eager path,
/// which resolves them after, and it is the Django-faithful order:
/// `CacheNode.render` resolves its operands and consults the cache before it
/// touches `self.nodelist`. It also has to be this way — args resolved after a
/// body that declined to render would be resolved against a context the body
/// never got to write.
fn call_lazy_body_block_tag<L: TemplateLoader>(
    name: &str,
    args: &[String],
    children: &[Node],
    context: &mut Context,
    loader: Option<&L>,
) -> Result<(String, Vec<SiblingBinding>)> {
    let resolved_args = resolve_block_tag_args(name, args, context);
    context.take_provenance_flatten();
    // #2710: through the ONE bridge, so a deferred `block.super` is
    // materialised for the flat map Python resolves against.
    let context_map = bridged_context_map(context)?;
    let raw_py = context.render_raw_py_objects();
    let autoescape = context.autoescape();

    let (answered, state, literal) = crate::registry::call_block_handler_before_body(
        name,
        &resolved_args,
        &context_map,
        raw_py.as_deref(),
        autoescape,
    )
    .map_err(|e| handler_call_error("Block tag", name, e))?;
    if let Some(html) = answered {
        context.record_provenance_flatten((String::new(), vec![], vec![], literal), String::new());
        return Ok((html, Vec::new()));
    }

    // Declined: the body renders, and the handler is called back with it.
    // `resolved_args`, `context_map` and `raw_py` are deliberately the SAME
    // pre-body snapshot `before_body` answered against, so a handler that
    // re-reads them in phase two reads what it decided on. Rebuilding them
    // here would let the body's own writes change the answer between the two
    // halves of one call — a `{% cache %}` looking a key up under one context
    // and storing under another would store a key nobody can find again.
    // Cache metadata must describe this body even for plain/WS renders.
    // A fresh notification scope keeps surrounding literal bytes out of the entry.
    let output = context.with_isolated_provenance_flatten(|context| {
        render_nodes_output::<L, crate::provenance::Rendered>(children, context, loader)
    })?;
    let text = output.to_string();
    let flattened =
        djust_core::context::flatten_authored_output(output.into_authored_output(), text);
    let literal_only = flattened.3.html.clone();

    let literal_blocked = flattened.3.blocked;
    let content = flattened.0.clone();
    let mut handler_context = std::ops::Deref::deref(&context_map).clone();
    handler_context.insert(
        "_djust_body_literal_blocked".into(),
        Value::Bool(literal_blocked),
    );
    if let Some(blank) = &flattened.3.blank_html {
        handler_context.insert(
            "_djust_body_blank_only".into(),
            Value::String(blank.clone()),
        );
    }
    if let Some(literal_only) = literal_only {
        handler_context.insert(
            "_djust_body_literal_only".into(),
            Value::String(literal_only),
        );
    }
    let html = crate::registry::call_block_handler_after_body(
        name,
        &resolved_args,
        &content,
        &handler_context,
        raw_py.as_deref(),
        &state,
        autoescape,
    )
    .map_err(|e| handler_call_error("Block tag", name, e))?;
    context.record_provenance_flatten(
        djust_core::context::flatten_authored_output(flattened, html.clone()),
        String::new(),
    );
    Ok((html, Vec::new()))
}

/// Call a [`Node::RawBlockCustomTag`]'s handler — the ONE site for both the
/// standalone arm and `sibling_updates` (#2558).
///
/// The args cross as literal TOKENS (`TagArg::plain` — Django resolves them
/// itself, the `RESOLVE_ARG_POSITIONS = frozenset()` contract of every
/// bridged handler, #2547) and the body as the un-rendered source string.
fn call_raw_block_tag(
    name: &str,
    args: &[String],
    body: &str,
    context: &Context,
) -> Result<(String, Vec<SiblingBinding>)> {
    // The body is source the handler compiles and renders itself; only a
    // handler declaring `EMITS_BODY` reports the bindings of that render.
    let _bindings = (!crate::registry::raw_block_handler_emits_body(name))
        .then(crate::model_bindings::Suppress::begin);
    let plain: Vec<TagArg> = args.iter().map(|a| TagArg::plain(a.clone())).collect();
    // #2710: through the ONE bridge, so a deferred `block.super` is
    // materialised for the flat map Python resolves against.
    let context_map = bridged_context_map(context)?;
    let raw_py = context.render_raw_py_objects();
    let (html, bindings) = crate::registry::call_raw_block_handler_with_bindings(
        name,
        &plain,
        body,
        &context_map,
        raw_py.as_deref(),
        &context.safe_key_paths(),
        context.autoescape(),
    )?;
    // Raw translation output is opaque. Resolving a Python-side operand
    // (including an unused block.super binding) is not an emitted capture.
    context.take_provenance_flatten();
    Ok((html, bindings.into_iter().map(sibling_binding).collect()))
}

/// Resolve a scope node's operand (`"de"`, a variable, a filter chain) to
/// the value the Python scope hook receives (#2558): a string, or `None`.
///
/// Literals FIRST through the ONE literal recogniser (`django_literal`,
/// #2376): `{% language "de" %}` is a quoted literal, and the resolver
/// channels do not strip quotes — a miss here would hand the override an
/// empty string and silently deactivate instead of switching (fixed in the
/// first pass of this row after the probe showed `{% timezone
/// "Europe/Paris" %}` rendering UTC).
///
/// `None` and `""` are DIFFERENT operands to Django and stay different
/// here. `{% language None %}` resolves the context builtin to Python
/// `None`, and `translation.override(None)` DEACTIVATES (`get_language()`
/// is then `None`); a missing variable resolves to `string_if_invalid`,
/// `""`, and `translation.override("")` activates the fallback language
/// (`en-us` on the default settings). Measured on Django 5.2: `[None]`
/// against `[en-us]`. The first pass collapsed both to `""` and the Python
/// hook mapped `""` to `None` — two wrongs that happened to agree on the
/// scoreboard's one `{% language %}` cell. For `{% timezone %}` the split is
/// sharper still: `override(None)` deactivates while `override("")` raises
/// Django's own `ValueError` (`ZoneInfo keys must be normalized …`).
fn scope_operand_string(expr: &str, context: &Context) -> Option<String> {
    if let Some((value, _)) = django_literal(expr) {
        return Some(value_to_arg_string(&value));
    }
    match resolve_tag_operand_value(expr, context) {
        Some(Value::None) => None,
        Some(Value::Missing) | None => Some(String::new()),
        Some(value) => Some(value_to_arg_string(&value)),
    }
}

/// A scope hook's failure as the renderer reports it (#2558): a Python
/// exception raised INSIDE the hook (`ZoneInfoNotFoundError` for
/// `{% timezone "Bogus/Zone" %}`, Django's `ValueError` for `""`) crosses
/// WHOLE with its type, exactly as a bridged library tag's does (#2547);
/// only a registry failure is re-labelled as an engine error.
fn scope_hook_error(what: &str, err: DjangoRustError) -> DjangoRustError {
    match err {
        DjangoRustError::PythonException(_) => err,
        other => DjangoRustError::TemplateError(format!("{what} failed: {other}")),
    }
}

/// A `{% language %}` / `{% timezone %}` exit hook, run on the way out of the
/// block — on the `Ok` path, the `Err` path AND the panic-unwind path (#2597).
type ScopeExitFn = fn(Option<&Py<PyAny>>) -> Result<()>;

/// Runs a scope exit hook exactly once on the way out of a `{% language %}` or
/// `{% timezone %}` block.
///
/// [`release`](ScopeExitGuard::release) is the ordinary path and hands the
/// hook's own `Result` back to the caller, so a failing exit can still be
/// reported. `Drop` is the PANIC path: a child node that unwinds skips every
/// statement after the render call, and these overrides live on a POOLED
/// worker thread — a leaked `translation.override` serves the wrong language
/// to whatever renders on that thread next. Nothing can be returned while
/// unwinding, so the hook's own error is swallowed there; leaving the override
/// installed would be strictly worse.
///
/// The two `Localize`/`LocalTime` siblings in the same match get the same
/// treatment from [`UseL10nGuard`] and [`ActiveTimezoneGuard`]. Fixing two of
/// the four arms would be the parallel-path drift, not the cure (#1646).
struct ScopeExitGuard {
    token: Option<Py<PyAny>>,
    exit: ScopeExitFn,
    armed: bool,
}

impl ScopeExitGuard {
    fn new(token: Option<Py<PyAny>>, exit: ScopeExitFn) -> Self {
        Self {
            token,
            exit,
            armed: true,
        }
    }

    /// The non-panicking exit. Disarms `Drop` first, so the hook runs exactly
    /// once whichever way the frame leaves.
    fn release(mut self) -> Result<()> {
        self.armed = false;
        (self.exit)(self.token.as_ref())
    }
}

impl Drop for ScopeExitGuard {
    fn drop(&mut self) {
        if self.armed {
            let _ = (self.exit)(self.token.as_ref());
        }
    }
}

/// Render a [`Node::Language`] (#2558): enter the Python-side override,
/// render the children in Rust, exit on ALL THREE paths — `Ok`, `Err` and a
/// panicking child (#2597). A leak here installs the WRONG LANGUAGE on the
/// pooled worker thread, which then serves the next render.
fn render_language_scope<L: TemplateLoader, R: RenderOutput>(
    expr: &str,
    children: &[Node],
    context: &mut Context,
    loader: Option<&L>,
) -> Result<R> {
    let lang = scope_operand_string(expr, context);
    let token = crate::registry::language_scope_enter(lang.as_deref())
        .map_err(|e| scope_hook_error("language scope enter", e))?;
    let guard = ScopeExitGuard::new(token, crate::registry::language_scope_exit);
    let result = render_nodes_output::<L, R>(children, context, loader);
    if let Err(exit_err) = guard.release() {
        if result.is_ok() {
            return Err(scope_hook_error("language scope exit", exit_err));
        }
    }
    result
}

/// Render a [`Node::Timezone`] (#2558) — the timezone twin of
/// [`render_language_scope`], panic-guarded the same way (#2597).
fn render_timezone_scope<L: TemplateLoader, R: RenderOutput>(
    expr: &str,
    children: &[Node],
    context: &mut Context,
    loader: Option<&L>,
) -> Result<R> {
    let zone = scope_operand_string(expr, context);
    let token = crate::registry::timezone_scope_enter(zone.as_deref())
        .map_err(|e| scope_hook_error("timezone scope enter", e))?;
    let guard = ScopeExitGuard::new(token, crate::registry::timezone_scope_exit);
    let result = render_nodes_output::<L, R>(children, context, loader);
    if let Err(exit_err) = guard.release() {
        if result.is_ok() {
            return Err(scope_hook_error("timezone scope exit", exit_err));
        }
    }
    result
}

/// A registry [`crate::registry::HandlerBinding`] as a [`SiblingBinding`].
fn sibling_binding(binding: crate::registry::HandlerBinding) -> SiblingBinding {
    SiblingBinding {
        literal: false,
        capture: None,
        upward: false,
        name: binding.name,
        value: binding.value,
        safe: binding.safe,
    }
}

/// Serialize a resolved template-tag argument [`Value`] to the string a
/// Python tag handler receives.
///
/// Scalars (`String`, `Integer`, `Float`, `Bool`, …) inline via
/// [`Value`]'s `Display`. **Lists and objects are JSON-encoded** so the
/// handler can recover the structured payload — a plain `to_string()`
/// would emit the opaque `"[List]"` / `"[Object]"` placeholder and lose
/// the data.
///
/// This is the single source of truth for arg encoding across ALL THREE
/// tag-dispatch paths — [`Node::CustomTag`], [`Node::AssignTag`] (via
/// [`resolve_tag_arg`]), and [`Node::BlockCustomTag`] (also via
/// [`resolve_tag_arg`]). Hoisted from two inline copies (one in
/// `resolve_tag_arg`, one in the `CustomTag` arm) plus a third path that
/// silently did NOT encode (`BlockCustomTag`) to retire the
/// `[List]`/`[Object]`-collapse parallel-path-drift class (CLAUDE.md
/// #1646, issue #2042).
fn value_to_arg_string(v: &Value) -> String {
    // A carried MODEL (#3888) is its floored dict here, as every model was before it was a handle:
    // a handler parses this text, and `{% data_table rows=rows %}` reads dict rows. A model inside
    // a list reaches the same dict through `Value`'s `Serialize`; a bare one (a loop variable,
    // `{% with u=rows|first %}`) comes through this early return. Ahead of the `match` so no new
    // flatten site is added beside it (the provenance inventory pins those).
    if let Value::Encoded(e) = v {
        if let Some(Ok(text)) = e.floored_model_dict().map(|d| serde_json::to_string(&d)) {
            return text;
        }
    }
    match v {
        // Tuple included: a structured arg must be JSON-encoded, not collapsed
        // to its Display form — the #2042 `[List]`-collapse class (#2203).
        //
        // And a dict VIEW (#2340), for exactly the same reason one variant
        // over: `{% regroup p.items by … %}` hands its source through here,
        // and before this arm existed the view fell to `_ => v.to_string()`
        // and the handler received the text `dict_items([…])` instead of the
        // rows. That is the #2042 collapse with a different placeholder — and
        // the compiler could not ask about it, because this match has a `_`.
        Value::List(_)
        | Value::Tuple(_)
        | Value::NamedTuple { .. }
        | Value::Object(_)
        | Value::DictView { .. } => serde_json::to_string(v).unwrap_or_else(|_| v.to_string()),
        _ => v.to_string(),
    }
}

/// Resolve a [`Node::CustomTag`]'s args, honoring the handler's declared
/// `RESOLVE_ARG_POSITIONS` policy (#2423) and then #2416's `SafeData` rule.
///
/// The inline-tag twin of [`resolve_assign_tag_args`], and the ONE place the
/// two rules compose. They arrived from opposite directions — #2416 replaced
/// this arm's hand-rolled resolution with [`resolve_custom_tag_arg`], #2423
/// wrapped that same resolution in a policy check — so stating the order once,
/// here, is what keeps them from being re-derived differently at a second site.
///
/// # The order, and why the policy comes first
///
/// A declared-literal position short-circuits BEFORE any resolution. That is
/// the point of the policy: the handler asked for the token because resolution
/// is lossy for it. `{% render_slot slots.col.0.content %}` and a hostile
/// `{% render_slot p %}` are the same opaque string once flattened, and only
/// the un-resolved path can tell a slot's already-escaped content from a bare
/// context value.
///
/// # `safe` on the literal-passthrough path is FALSE, and that is a decision
///
/// The passthrough returns [`TagArg::plain`] — never `marked` — even though
/// the bytes are the template author's own, which is the exact argument #2416
/// uses to mint a `SafeString` for a RESOLVED quoted literal. The two cases
/// are not the same, and conflating them is the permissive direction:
///
/// * A resolved quoted literal is a **value**. `django_literal` hands back the
///   unescaped text and those exact bytes reach the page, which is why Django
///   marks them (`Variable.__init__` ends its quoted branch with
///   `mark_safe(unescape_string_literal(var))`). The grant describes bytes
///   that are already what the reader will see.
/// * A passthrough token is a **name**. `slots.col.0.content`, `p`,
///   `"slots.col.0"` — quotes included — are references the handler is about
///   to resolve into something else entirely. `SafeData` asserts "these bytes
///   are ready for the page"; that assertion is not true of a name, and it says
///   nothing whatever about the value the name resolves to. Mint it and a
///   handler that carries the marker forward onto its resolved value would let
///   a hostile `p` ride a grant issued for the one character `p` — which is
///   the class #2379 and #2421 closed, on the one handler (`render_slot`) that
///   made it framework-reachable with no `|safe` and no `mark_safe`.
///
/// Django has no rule to match here, because Django never hands a
/// `simple_tag` an un-resolved token at all — the policy is a djust extension
/// for handlers that must do their own resolution. With no reference
/// behaviour to copy, the escaping direction is the one to fail in.
///
/// It costs nothing: `render_slot`, the only handler that declares a policy,
/// does not read its argument's marker. It resolves the path itself and marks
/// its own RETURN, at the one exit where the path terminates in a slot
/// entry's `content` — a structural discriminator in Python, not a bit
/// carried across the boundary.
fn resolve_custom_tag_args(name: &str, args: &[String], context: &Context) -> Vec<TagArg> {
    let resolve_positions = crate::registry::tag_handler_resolve_positions(name);
    // Django's `as var` tail (#2563): for a handler that declared
    // `ACCEPTS_AS_VAR`, the last two tokens are `as` + a NAME when the
    // second-last token is the literal `as` — exactly Django's
    // `bits[-2] == "as"` test in `url()`. They are names, not values:
    // resolving them handed the handler two empty strings and no way to tell
    // `{% url named as v %}` from `{% url named "" "" %}`. Passed as tokens,
    // with no grant, like every other passthrough position.
    //
    // This is the ONE site that answers "is there an `as` tail?" (#2563
    // review). The NAME half leaves here as [`TagArg::as_var_name`], so the
    // handler READS the answer rather than re-deriving it from its resolved
    // arguments — where a `'as'` literal or a variable holding `"as"` would
    // have manufactured a false positive and silently swallowed the
    // `NoReverseMatch`. See that constructor's doc comment.
    let as_tail_start = if crate::registry::tag_handler_accepts_as_var(name)
        && args.len() >= 2
        && args[args.len() - 2] == "as"
    {
        args.len() - 2
    } else {
        usize::MAX
    };
    args.iter()
        .enumerate()
        .map(|(position, arg)| {
            if position >= as_tail_start {
                // The `as` tail. Both tokens are passthrough; only the NAME —
                // the one the handler consumes — carries the marker.
                return if position == as_tail_start {
                    TagArg::plain(arg.clone())
                } else {
                    TagArg::as_var_name(arg.clone())
                };
            }
            if resolve_positions
                .as_ref()
                .is_some_and(|declared| !declared.contains(&position))
            {
                // A position the handler wants LITERAL. Passed exactly as the
                // template wrote it — quotes, dots and all — and with NO
                // grant. See the doc comment above for why the grant is
                // withheld from a token even though it is author-written.
                return TagArg::plain(arg.clone());
            }
            resolve_custom_tag_arg(arg, context)
        })
        .collect()
}

/// Resolve ONE [`Node::CustomTag`] operand into the `(text, SafeData)` pair
/// the Python handler receives (#2416).
///
/// # The two divergences this closes
///
/// Django's `SimpleNode.render` builds each operand with
/// `parser.compile_filter(bit)` and resolves it with
/// `FilterExpression.resolve(context)`, handing the handler the resolved
/// **object**. djust flattened every operand to a `String` through
/// [`value_to_arg_string`], which lost two things Django keeps:
///
/// 1. **The `SafeData` marker.** `{% ct_cond p %}` over
///    `p = mark_safe("<img …>")` — a handler whose body is the ordinary
///    defensive `conditional_escape(value)` — is a NO-OP in Django and the
///    markup renders; djust handed it a bare `str`, so the handler's own
///    escape fired. #2290's finding on the ARGUMENT side of the tag registry
///    rather than the filter registry.
///
/// 2. **A quoted literal's quotes.** Django's `Variable('"<b>"')` runs
///    `mark_safe(unescape_string_literal(var))`, so the literal loses its
///    surrounding quotes AND arrives as `SafeData`; djust passed the token
///    verbatim, so `{% ct_ident "<b>" %}` handed the handler the five
///    characters `"<b>"` and (since #2379) the return escape spelled them out
///    as `&quot;&lt;b&gt;&quot;`. This is not only a markup problem —
///    `{% t "post" %}` handed the handler `"post"` WITH the quotes, where
///    Django hands it `post`.
///
/// Both were MASKED before #2379: the marker was lost on the way in, the
/// bridge emitted the return raw on the way out, and the two wrongs cancelled.
///
/// # Why `get_value_safe` and not a second literal rule
///
/// [`get_value_safe`] already answers both questions — it ends at
/// [`django_literal`], the ONE place a bare token is recognized as a literal
/// and the ONE place the grant one carries is minted (#2376) — and it is the
/// same bool that decides whether `{{ p }}` escapes. Writing a literal rule
/// here would be a second mechanism shadowing the first (#2233); calling the
/// existing one is what makes `{% t "<b>" %}` and `{{ "<b>" }}` answer from
/// the same place by construction.
///
/// # What is deliberately NOT marked
///
/// * **A `key=value` composite.** The transported text is `key=<value>`, not
///   the value — marking it would mark the `key=` bytes too, and djust's
///   kwarg channel has no way to spell "the value half is safe". Django's
///   `simple_tag` passes a real kwarg, which this channel cannot represent at
///   all. Left over-escaping, and unchanged in every other respect.
/// * **Anything that is not a `Value::String`.** Django's `SafeData` is a
///   `str` subclass, so an `Integer`, `Float`, `Bool`, `None`, list or dict is
///   never `SafeData` — and a JSON-encoded container's brackets are structure
///   rather than markup. [`tag_arg`] enforces this, which is what keeps the
///   grant from widening past what Django grants.
/// * **An operand that did not resolve.** The raw token is kept, exactly as
///   before, with no grant.
fn resolve_custom_tag_arg(arg: &str, context: &Context) -> TagArg {
    let arg_trimmed = arg.trim();
    // The literal test comes FIRST, before the `key=value` split, exactly as it
    // did before this change: `{% t "a=b" %}` is one quoted literal and must
    // not be torn into a keyword operand.
    if strip_quotes(arg_trimmed).is_some() {
        return match get_value_safe(arg_trimmed, context) {
            Ok((value, safe)) => tag_arg(&value, safe),
            Err(_) => TagArg::plain(arg.to_string()),
        };
    }
    if let Some(eq_pos) = arg.find('=') {
        // Named parameter: key=value. Unchanged, and unmarked — see the doc
        // comment above for why the composite cannot carry the grant.
        let key = &arg[..eq_pos];
        let value = arg[eq_pos + 1..].trim();
        if strip_quotes(value).is_some() {
            return TagArg::plain(arg.to_string());
        }
        return match get_value(value, context) {
            Ok(resolved) => TagArg::plain(format!("{}={}", key, value_to_arg_string(&resolved))),
            Err(_) => TagArg::plain(arg.to_string()),
        };
    }
    match get_value_safe(arg_trimmed, context) {
        Ok((value, safe)) => tag_arg(&value, safe),
        Err(_) => TagArg::plain(arg.to_string()),
    }
}

/// A resolved [`Value`] plus its runtime-safe flag, as the tag-argument
/// channel transports them (#2416).
///
/// The `matches!` narrowing is the security boundary of the whole change and
/// is Django's own: `SafeString` is a `str` subclass, so ONLY a string can be
/// `SafeData`. Without it a `mark_safe`d LIST — which `Context::is_safe` can
/// legitimately answer `true` for — would hand the handler its JSON encoding
/// with a grant, i.e. mark bytes the renderer synthesized rather than bytes
/// anyone vouched for.
fn tag_arg(value: &Value, safe: bool) -> TagArg {
    let text = value_to_arg_string(value);
    if safe
        && matches!(
            value,
            Value::String(_) | Value::SafeString(_) | Value::ModelName(_, _)
        )
    {
        TagArg::marked(text)
    } else {
        TagArg::plain(text)
    }
}

/// Resolve an assign-tag argument against the render context.
///
/// - Quoted string literals are returned unchanged.
/// - `key=value` pairs resolve `value` against the context.
/// - Bare names present in the context inline their value; **lists and
///   objects are JSON-encoded** (via [`value_to_arg_string`]) so the
///   Python handler can recover the structured data — a plain
///   `to_string()` would emit the opaque `"[List]"` / `"[Object]"`
///   placeholder and lose the payload. This is what lets built-in
///   handlers like `regroup` receive the source list.
/// - Names **not** in the context are returned unchanged (kept literal),
///   so keyword operands such as regroup's `by` / `as` tokens and bare
///   attribute names survive rather than collapsing to an empty string.
/// - **Filter chains apply** (#2333) — see [`resolve_tag_operand`].
///
/// Shared by the [`Node::AssignTag`] and [`Node::BlockCustomTag`]
/// dispatch paths. [`Node::CustomTag`] keeps its own filter-aware
/// `get_value` resolver but shares the same [`value_to_arg_string`]
/// encoding.
fn resolve_tag_arg(arg: &str, context: &Context) -> String {
    let arg_trimmed = arg.trim();
    if (arg_trimmed.starts_with('"') && arg_trimmed.ends_with('"'))
        || (arg_trimmed.starts_with('\'') && arg_trimmed.ends_with('\''))
    {
        return arg.to_string();
    }
    if let Some(eq_pos) = arg.find('=') {
        let key = &arg[..eq_pos];
        let value = arg[eq_pos + 1..].trim();
        if (value.starts_with('"') && value.ends_with('"'))
            || (value.starts_with('\'') && value.ends_with('\''))
        {
            return arg.to_string();
        }
        return match resolve_tag_operand(value, context) {
            Some(resolved) => format!("{key}={resolved}"),
            None => arg.to_string(),
        };
    }
    match resolve_tag_operand(arg_trimmed, context) {
        Some(resolved) => resolved,
        None => arg.to_string(),
    }
}

/// The one operand resolution for the assign-tag / block-custom-tag arg
/// channel. `None` means "did not resolve", and the caller keeps the raw
/// token — the contract that lets regroup's `by` / `as` / `<attr>` operands
/// through untouched.
///
/// **Filter-aware for a pipe-bearing expression** (#2333). Django compiles an
/// assign tag's source with `parser.compile_filter`, so
/// `{% regroup cities|dictsort:"country" by country as by_country %}` — close
/// to the canonical idiom, since Django's own `regroup` docs open by noting
/// the input usually needs sorting first — must apply the chain. Before this
/// the plain `context.get` asked for a variable literally NAMED
/// `cities|dictsort:"country"`, missed, and passed the template's own source
/// text to the handler, which decoded nothing: `{{ g|length }}` rendered `0`
/// and every `{% for %}` over the groups rendered nothing. That is the fourth
/// and last operand channel of the four #2325 enumerated (#1646).
///
/// The pipe is the guard, and it is load-bearing rather than a shortcut:
/// unlike the renderer's four sites, this channel's contract is "unresolved ⇒
/// pass the raw token", and `get_value`'s literal arms have no way to say
/// "unresolved" — they would answer `Bool(true)` for regroup's own `by`-style
/// keyword operand spelled `True`, `Integer(5)` for a bare `5`, and so turn a
/// literal token into a value. Routing only pipe-bearing expressions through
/// `get_value` changes exactly the cells that resolve to the raw source today.
fn resolve_tag_operand(expr: &str, context: &Context) -> Option<String> {
    resolve_tag_operand_value(expr, context).map(|value| value_to_arg_string(&value))
}

/// The resolution half of [`resolve_tag_operand`], before any encoding.
///
/// Split out (#2385) so the two arg channels — the historical
/// [`value_to_arg_string`] one and the value channel
/// [`value_channel_arg_string`] — resolve through ONE function and can only
/// ever differ in how they SERIALIZE the answer, never in what they resolve
/// (#1646). `None` still means "did not resolve", and every caller keeps the
/// raw token for it.
fn resolve_tag_operand_value(expr: &str, context: &Context) -> Option<Value> {
    if expr.contains('|') {
        // The runtime-safe flag `get_value_safe` also reports is discarded, as
        // at the renderer's four sites: this value is JSON-encoded and handed
        // to a Python handler whose output is escaped by the normal rules, so
        // a filtered operand can only ever be escaped at least as hard as the
        // raw token it replaces.
        return match get_value(expr, context) {
            // A miss anywhere in the chain leaves `Missing`, which is this
            // channel's "did not resolve" — the caller keeps the raw token,
            // exactly as an unknown bare name does today.
            Ok(Value::Missing) | Err(_) => None,
            Ok(value) => Some(value),
        };
    }
    // `Context::resolve`, NOT `Context::get` (#2368). `d.items` / `.keys` /
    // `.values` live in `resolve` — `dict_view` is only reachable from there,
    // which is where #2334 put it — so the pipe branch above saw a view and
    // this one did not. `{% regroup p.values by k as g %}` therefore fell to
    // the "unresolved ⇒ keep the raw token" contract, the handler decoded
    // nothing, and `{{ g|length }}` rendered `0`: silently, with no exception
    // and no warning. Same shape as #2333, one operand form over — that fix
    // made this channel FILTER-aware and left it dict-view-blind.
    //
    // `resolve` is strictly wider than `get`, and each thing it adds was
    // decided rather than inherited:
    //
    // * **the dict views** — the point of the change;
    // * **the raw-Python sidecar walk plus ADR-024's auto-call** — the same
    //   widening the pipe branch already has, since `get_value_safe` ends with
    //   a `context.resolve` fallback. A tag operand naming a model attribute
    //   resolved through `p|<filter>` and not through `p` alone, which is the
    //   #1646 split this closes;
    // * **`template_builtin`** — textually inert here. `Value::None` /
    //   `Bool(true)` / `Bool(false)` serialize back to `None` / `True` /
    //   `False`, byte-identical to the raw tokens the miss path would have
    //   passed.
    //
    // The keyword-operand hazard #2041's `RESOLVE_ARG_POSITIONS` exists to
    // prevent is unaffected: a handler that declares one (regroup declares
    // `{0}`) never routes its `by` / `<attr>` / `as` / `<var>` tokens through
    // this function at all — `resolve_assign_tag_args` passes them through raw
    // before this is reached. For a handler that declares none, every arg was
    // already being resolved through `get`; the only newly-shadowable spelling
    // is a name present ONLY in the raw-Python sidecar.
    //
    // `Err` is a miss, exactly as in the pipe branch: an exception raised
    // inside an auto-called method leaves the raw token rather than aborting
    // the render, which is what this channel's contract has always done for a
    // name it cannot answer.
    match context.resolve(expr) {
        Ok(Some(value)) => Some(value),
        Ok(None) | Err(_) => None,
    }
}

/// Serialize a resolved arg for a **value-channel** position — one the
/// handler declared in `RESOLVE_ARG_POSITIONS` (#2385).
///
/// Identical to [`value_to_arg_string`] except for [`Value::String`] and
/// [`Value::Bool`], which are JSON-encoded rather than inlined bare.
///
/// The quoting is not cosmetic; it is what makes the channel decodable at all.
/// This channel's contract is "unresolved ⇒ the caller keeps the raw token",
/// so a resolved string and an unresolved bare name arrived at the handler as
/// the SAME bytes: `{% regroup s by k as g %}` with `s = "ab"` and
/// `{% regroup nope by k as g %}` both handed it `ab` / `nope`. The handler
/// could only guess, and guessed by looking the text up as a context key —
/// which made `s = "q"` group over the UNRELATED variable `q` when one
/// existed, and rejected every real string source otherwise. Quoting the
/// string is the type tag that ambiguity needed.
///
/// Only `String` is treated this way, and the boundary is deliberate:
///
/// * `Decimal` / `BigInt` also serialize as JSON strings (their exact digits
///   would not survive a JSON number), so routing them through here would tell
///   the handler a `Decimal` is a sequence of characters — where Python raises
///   `TypeError` (`'decimal.Decimal' object is not iterable`; the spelling is
///   the interpreter's, #3255). Their `Display` form is already unambiguous, so
///   they keep it.
/// * `List` / `Tuple` / `Object` / `DictView` were ALREADY JSON — that is what
///   [`value_to_arg_string`] exists for — so nothing changes for them.
/// * `Bool` IS re-encoded, as of #2463, and the sentence that used to stand
///   here — "every other scalar's `Display` form (`42`, `True`, `None`,
///   `1.5`) is unambiguous against a bare name" — was false of exactly this
///   one. `42` and `1.5` ARE valid JSON, so the handler's `json.loads`
///   decodes them and refuses a non-iterable the way Django does; Python's
///   `True` / `False` are NOT, so `json.loads` raised, the handler took its
///   "this must be an unresolved bare name" branch, looked up a context key
///   called `True`, found nothing, and answered NO GROUPS. Django raises
///   `TypeError: 'bool' object is not iterable`. Encoding the bool as JSON
///   `true` / `false` is the same type tag the `String` arm above is, for the
///   same reason — a value that is not valid JSON is indistinguishable from a
///   token on this channel.
/// * `None` keeps its `Display` form. It is the one spelling where the
///   mis-decode is HARMLESS: the fallback lookup answers `None`, and `None`
///   is exactly what Django's `if obj_list is None` arm wants. Encoding it as
///   `null` would be more honest and change no output; left alone rather than
///   ridden along on a bug fix (#1079).
///
/// Reached only for a handler that DECLARES `RESOLVE_ARG_POSITIONS`, and only
/// at a position inside that set — the positions it declares are, by
/// construction, the ones it wants as VALUES rather than as tokens. A handler
/// that declares no policy is untouched.
fn value_channel_arg_string(v: &Value) -> String {
    match v {
        Value::String(s) | Value::SafeString(s) | Value::ModelName(s, _) => {
            serde_json::to_string(s).unwrap_or_else(|_| s.clone())
        }
        // JSON `true` / `false`, not Python's `True` / `False` (#2463).
        Value::Bool(b) => if *b { "true" } else { "false" }.to_string(),
        // A carried COLLECTION, as its ITEMS (#2477/#2489).
        //
        // `{% regroup tags by k %}` over a `set` hands its source through
        // here, and a `Value::Encoded` fell to `value_to_arg_string`'s `_` arm
        // — so the handler received the text `{'a'}`, which is neither JSON
        // nor a variable name. `_decode_source` looked it up, missed, and
        // built ZERO groups where Django builds one. Django's `RegroupNode`
        // runs `groupby` over whatever the operand resolved to, which for a
        // set is its ELEMENTS.
        //
        // It only became reachable when the conversion learned to carry a
        // truthy collection: before that a `set` crossed as a `Value::String`
        // and took the arm above, so the handler decoded a string and iterated
        // its CHARACTERS — agreeing with Django by accident, on the same
        // mechanism that made `{{ p|length }}` count repr characters.
        //
        // HERE and not in `value_to_arg_string`, and that placement is the
        // whole of it: the two encoders have opposite consumers. This channel
        // is reached only for a position a handler DECLARED, which by
        // construction is one it wants as a VALUE and will decode. The general
        // encoder feeds a custom tag that renders its argument, and there the
        // display is what Django shows — `{% ct_ident tags %}` prints
        // `{'a'}`, not `["a"]`. Putting the arm in the general encoder moved
        // twenty-one `@ctag` cells the wrong way, which is how the split was
        // found.
        //
        // An `Encoded` with no items (a `datetime`, a `complex(0)`, a
        // zero-`__len__` class) falls through: there is nothing to encode, and
        // that cell is #2448's, unchanged here.
        Value::Encoded(e) if e.items.is_some() => {
            serde_json::to_string(&e.items).unwrap_or_else(|_| v.to_string())
        }
        _ => value_to_arg_string(v),
    }
}

/// [`resolve_tag_arg`] for a value-channel position (#2385).
///
/// Same resolution, [`value_channel_arg_string`] encoding. A quoted literal is
/// re-encoded rather than passed through verbatim, so that BOTH quote
/// spellings reach the handler as the same JSON — Django resolves
/// `{% regroup 'abc' … %}` and `{% regroup "abc" … %}` to the identical
/// `str`, and before this the single-quoted spelling was not valid JSON and
/// decoded as nothing.
fn resolve_tag_value_arg(arg: &str, context: &Context) -> String {
    let arg_trimmed = arg.trim();
    if let Some(literal) = strip_quotes(arg_trimmed) {
        return serde_json::to_string(literal).unwrap_or_else(|_| arg.to_string());
    }
    match resolve_tag_operand_value(arg_trimmed, context) {
        Some(value) => value_channel_arg_string(&value),
        None => arg.to_string(),
    }
}

/// The text inside a matching pair of single or double quotes, or `None`.
fn strip_quotes(token: &str) -> Option<&str> {
    let bytes = token.as_bytes();
    if bytes.len() >= 2
        && ((bytes[0] == b'"' && bytes[bytes.len() - 1] == b'"')
            || (bytes[0] == b'\'' && bytes[bytes.len() - 1] == b'\''))
    {
        return Some(&token[1..token.len() - 1]);
    }
    None
}

// Localize a bare number for output, leaving every other value untouched.
thread_local! {
    /// The `{% localize %}` scope stack (#2558): the innermost
    /// `{% localize on|off %}` block's flag, mirroring Django's
    /// `Context.use_l10n` flag. Entered/exited lexically by the
    /// `Node::Localize` arm in the same call frame.
    static USE_L10N_STACK: std::cell::RefCell<Vec<bool>> =
        const { std::cell::RefCell::new(Vec::new()) };
}

/// Pops [`USE_L10N_STACK`] on the way out of a `{% localize %}` block —
/// including when a child node PANICS and the stack unwinds. Without the
/// `Drop`, a panic leaks the flag onto the thread-local, and the next render
/// on that (pooled) worker thread inherits a stale `localize` scope (#2558).
struct UseL10nGuard;

impl Drop for UseL10nGuard {
    fn drop(&mut self) {
        USE_L10N_STACK.with(|s| {
            s.borrow_mut().pop();
        });
    }
}

/// Restores the active timezone on the way out of a `{% localtime off %}`
/// block, on the panic path too. See [`UseL10nGuard`].
struct ActiveTimezoneGuard {
    prev: Option<String>,
}

impl Drop for ActiveTimezoneGuard {
    fn drop(&mut self) {
        crate::timezone::set_active_timezone(self.prev.as_deref());
    }
}

/// Swap the whole `{% localize %}` scope stack, returning the previous one.
///
/// Used ONLY by `crate::render_env::RenderEnvGuard` (ADR-029): a render entry
/// installs the environment's base scope (`RenderEnv::use_l10n`) on the way
/// in and puts the previous stack back on the way out — the panic-leak
/// class `UseL10nGuard` closes for one block, closed for the whole render.
pub(crate) fn replace_use_l10n_stack(stack: Vec<bool>) -> Vec<bool> {
    USE_L10N_STACK.with(|s| std::mem::replace(&mut *s.borrow_mut(), stack))
}

/// Is the innermost `{% localize %}` scope (if any) forcing l10n OFF?
fn use_l10n_forced_off() -> bool {
    USE_L10N_STACK.with(|s| s.borrow().last().copied() == Some(false))
}

/// One function rather than the expression inlined twice, so the two
/// variable-output sites cannot drift (#1646).
fn localize_if_number(value: &Value) -> Result<String> {
    Ok(match value {
        Value::Encoded(encoded) => {
            use pyo3::prelude::*;
            // Decided in Rust first: a non-temporal Encoded never attaches
            // to Python (this arm runs once per rendered value).
            // A carrier whose `__str__` RAISED at conversion (#2628,
            // `handle_only_encoded`): Django calls `str()` exactly here,
            // at `{{ v }}`, and propagates — `{{ v.attr }}` never calls
            // it, which is why the object still crossed with its handle.
            // Re-raised as the user's own exception, like any error a
            // template author's code raises mid-render (#2429 decided
            // `{{ p }}` over a raising `__str__` propagates on both
            // engines). Before the temporal branch: a `datetime` whose
            // tzinfo raises inside `__str__` is this carrier too.
            if encoded.str_raised() {
                if let Some(handle) = encoded.live.as_ref() {
                    return Python::attach(|py| -> Result<String> {
                        let text = handle
                            .bind(py)
                            .str()
                            .map_err(DjangoRustError::PythonException)?;
                        Ok(text.to_string_lossy().into_owned())
                    });
                }
            }
            if encoded.temporal_kind().is_none() {
                // `{{ v }}`'s sink, and the one that short-circuits `Display`
                // (#2717). A carrier the conversion declined for LENGTH whose
                // spelling is its items' list repr — a `list`, a `QuerySet`, a
                // djust queryset proxy — has to be spelled from its live
                // handle, or this returns `str(o)` of djust's own
                // serialization dicts. `container_spelling` answers `None` in
                // one integer compare for every other carrier, which is what
                // keeps this arm's "never attaches to Python" claim true for
                // them.
                return Ok(match value.container_spelling() {
                    Some(spelled) => spelled.to_string(),
                    None => encoded.display().to_string(),
                });
            }
            // `localize_temporal` resolved once per process, not per value.
            // `None` remembers that the module is absent (a bare-Rust test
            // harness), so that case stays a free fallback too.
            static LOCALIZE: pyo3::sync::PyOnceLock<Option<Py<PyAny>>> =
                pyo3::sync::PyOnceLock::new();
            return Python::attach(|py| -> PyResult<String> {
                let Some(value) = encoded.temporal_object(py)? else {
                    return Ok(encoded.display().to_string());
                };
                // `None` is cached ONLY for ImportError (a bare-Rust harness
                // with no djust package); any other failure propagates and
                // is retried next time rather than becoming a permanent
                // silent fallback. Note the callable OBJECT is cached, so
                // monkeypatching `djust.template_libraries.localize_temporal`
                // after first use has no effect — patch `django.utils.formats`.
                let localize =
                    LOCALIZE.get_or_try_init(py, || -> PyResult<Option<Py<PyAny>>> {
                        match py.import("djust.template_libraries") {
                            Ok(m) => Ok(Some(m.getattr("localize_temporal")?.unbind())),
                            Err(e) if e.is_instance_of::<pyo3::exceptions::PyImportError>(py) => {
                                Ok(None)
                            }
                            Err(e) => Err(e),
                        }
                    })?;
                let Some(localize) = localize else {
                    return Ok(encoded.display().to_string());
                };
                let use_l10n = USE_L10N_STACK.with(|stack| stack.borrow().last().copied());
                localize.bind(py).call1((value, use_l10n))?.extract()
            })
            // A failure inside `localize()` / `template_localtime()` is the
            // framework's, not the template author's: it must wrap with the
            // template origin like any other render error, so it is NOT
            // routed through `PythonException` (which marks user-raised).
            .map_err(|e| {
                DjangoRustError::TemplateError(format!("localizing {}: {e}", encoded.type_name))
            });
        }

        // Decimal included: a German site must localize it the same way it
        // localizes a float — which it did before #2214, when a Decimal simply
        // WAS a float (#2221).
        //
        // NOT "renders as bare digits", which an earlier version of this
        // comment claimed: over Django's >200-digit cutoff a Decimal renders in
        // scientific form. `localize_number_with` used to bail on anything
        // holding an `e`, so `1.230E-250` stayed `1.230e-250` where Django
        // gives `1,230e-250`. Fixed in #2242 by mirroring Django's own
        // scientific branch — the coefficient goes through the same
        // localisation path and the exponent passes through verbatim.
        // `BigInt` included for the same reason `Integer` is: Django's
        // `numberformat.format` groups an `int` regardless of width, so a
        // German site — or an English one with `USE_THOUSAND_SEPARATOR` —
        // renders `12.345.678.901.234.567.890`. It reached here as a `Float`
        // before #2260 and so was already being grouped, just from the wrong
        // digits.
        //
        // A NON-FINITE `Decimal` renders here where Django 5.2 raises, and
        // that is a DECIDED divergence (#2460), not an oversight. Django's
        // `numberformat.format` reaches
        //
        //     _, digits, exponent = number.as_tuple()
        //     if abs(exponent) + len(digits) > 200:      # <- raises
        //
        // and `Decimal("Infinity").as_tuple().exponent` is the STRING `'F'`
        // (`'n'` for NaN, `'N'` for sNaN), so `abs('F')` is an unhandled
        // `TypeError: bad operand type for abs(): 'str'` and a bare
        // `{{ p }}` 500s the page. Four measurements say it is Django's bug
        // and not its policy, and all four are asserted in
        // `python/tests/test_decimal_special_render_decision_2460.py`:
        //
        //   1. `float("inf")` renders `inf` in Django perfectly happily — the
        //      same mathematical value, refused only on the `Decimal` branch;
        //   2. the line that raises is a >200-DIGIT scientific-notation
        //      cutoff, a performance guard, not a validity check;
        //   3. `"{:f}".format(Decimal("Infinity"))` is `"Infinity"` — the
        //      answer Django's own `else` arm computes one line below the
        //      guard, and byte-identical to what djust emits here. djust is
        //      not inventing a rendering; it is producing Django's;
        //   4. Django itself puts those characters on the page one filter
        //      over: `floatformat`, `stringformat:"s"`, `safe`, `escape`,
        //      `force_escape`, `title` and `linebreaks` all render `Infinity`
        //      for the same value.
        //
        // Matching the refusal would turn a rendered page into a 500 for a
        // value an ordinary `DecimalField` aggregate can hold, in exchange for
        // parity with a crash. Decided the way #2429 decided `json_script` —
        // and more easily, since `json.dumps`' refusal there is at least a
        // documented contract, where `abs('F')` is documented nowhere.
        //
        // `localize_plain` already passes these through untouched: its
        // digits-and-a-point guard rejects `Infinity`/`NaN`, so no locale can
        // put a thousand separator inside one.
        Value::Integer(_) | Value::Float(_) | Value::Decimal(_) | Value::BigInt(_) => {
            // Inside `{% localize off %}` (#2558) the raw triple is used —
            // Django's `render_value_in_context` localizes only when
            // `context.use_l10n` is on. The date half of the same block
            // (bare `{{ date }}`) is the #2221 piece-3 residue.
            if use_l10n_forced_off() {
                djust_core::locale::localize_number_unlocalized(&value.to_string(), false)
            } else {
                djust_core::locale::localize_number(&value.to_string())
            }
        }
        _ => value.to_string(),
    })
}

/// The token/value channels of the ASSIGN and BLOCK paths, unchanged by
/// #2416, expressed as [`TagArg`]s so all three registries take one argument
/// type (#1646).
///
/// Every position is `plain` — no `SafeData` grant — and that is a decision
/// rather than an omission. Those two channels have a contract the
/// [`Node::CustomTag`] one does not: "unresolved ⇒ the caller keeps the raw
/// token", which is what lets `{% regroup … by … as … %}`'s keyword operands
/// through and what `RESOLVE_ARG_POSITIONS` (#2041) and the JSON-quoting value
/// channel (#2385) are built on. A quoted literal there is deliberately passed
/// VERBATIM, quotes included, because the quotes are the type tag that makes
/// the channel decodable. Marking a resolved string safe there without first
/// settling that quoting convention would be half a change; an ASSIGN
/// handler's return is also a `dict[str, Value]` with no safety channel of its
/// own (`SiblingBinding.safe` is a hard `false`), so the grant would be
/// unobservable even if it were carried. Tracked as a named limit rather than
/// a silent one.
fn plain_args(texts: Vec<String>) -> Vec<TagArg> {
    texts.into_iter().map(TagArg::plain).collect()
}

/// Resolve an [`Node::AssignTag`]'s args, honoring the handler's declared
/// `RESOLVE_ARG_POSITIONS` policy (#2041).
///
/// Django never resolves an assign tag's keyword/name operands (e.g.
/// `{% regroup <source> by <attr> as <var> %}`'s `by` / `<attr>` / `as` /
/// `<var>`) against the outer context — only the source *expression*. The
/// Rust engine historically resolved *every* arg via [`resolve_tag_arg`],
/// so a context variable named like the `<attr>` token (djust auto-exposes
/// public view attrs) shadowed the per-item lookup: `<attr>` arrived as
/// that variable's value instead of the literal attribute name, and the
/// grouping was silently wrong.
///
/// A handler opts into literal operands by declaring a
/// `RESOLVE_ARG_POSITIONS` set (`{0}` for `regroup` — resolve only the
/// source). Positions in the set are resolved via [`resolve_tag_arg`]
/// (JSON-encoding structured values); every other position is passed
/// through as a raw token. When the handler declares no policy the set is
/// `None` and every arg is resolved — the historical default, unchanged
/// for any future assign tag that doesn't opt in.
///
/// This is the single arg-resolution entry point for ALL FOUR assign-tag
/// dispatch sites (`render_nodes_with_loader_mut`, `render_nodes_collecting`,
/// `render_nodes_partial`, and the individual `render_node_with_loader_mut`
/// arm) — the #1646 parallel-path cure, so the operand-mask can never drift
/// between them.
fn resolve_assign_tag_args(name: &str, args: &[String], context: &Context) -> Vec<String> {
    let resolve_positions = crate::registry::assign_handler_resolve_positions(name);
    args.iter()
        .enumerate()
        .map(|(i, arg)| match &resolve_positions {
            // Handler opted into literal operands and this position is NOT
            // one it wants resolved: pass the raw token (Django parity —
            // no context shadowing possible).
            Some(positions) if !positions.contains(&i) => arg.clone(),
            // A position the handler DECLARED: a value channel, so a resolved
            // `String` arrives JSON-quoted and is distinguishable from the raw
            // token an unresolved operand leaves behind (#2385).
            Some(_) => resolve_tag_value_arg(arg, context),
            // No policy at all — resolve every arg the historical way. The
            // encoding is unchanged for these handlers.
            None => resolve_tag_arg(arg, context),
        })
        .collect()
}

/// Render all nodes and return full HTML plus per-node fragments.
///
/// Used on the first render to populate the per-node HTML cache.
/// Like [`render_nodes_with_loader_mut`], supports context-mutating
/// [`Node::AssignTag`] siblings.
pub fn render_nodes_collecting<L: TemplateLoader>(
    nodes: &[Node],
    context: &Context,
    loader: Option<&L>,
) -> Result<(String, Vec<String>)> {
    let rendered = render_nodes_collecting_with_children(nodes, &[], context, loader)?;
    Ok((rendered.html, rendered.fragments))
}

/// [`render_nodes_collecting`], also filling the per-child fragment cache of
/// every top-level `{% if %}` / `{% with %}` / `{% block %}` (#4315), so the
/// first partial render after it can already reuse a wrapper's children.
/// `child_deps` is `parser::extract_wrapper_child_deps` of `nodes`; it decides
/// which children are worth keeping (empty: keep every child).
pub fn render_nodes_collecting_with_children<L: TemplateLoader>(
    nodes: &[Node],
    child_deps: &[Option<crate::parser::WrapperChildDeps>],
    context: &Context,
    loader: Option<&L>,
) -> Result<PartialRender> {
    let mut context = context.clone();
    let mut rendered = PartialRender {
        html: String::new(),
        fragments: Vec::with_capacity(nodes.len()),
        children: Vec::with_capacity(nodes.len()),
        changed: Vec::new(),
    };
    for (i, node) in nodes.iter().enumerate() {
        let mut children = None;
        let deps = child_deps.get(i).and_then(Option::as_ref);
        // Per-node dj-model records, replayed for a node a later partial
        // render serves from the cache (`model_bindings::reuse_node`).
        let mark = crate::model_bindings::begin_node();
        let fragment = match collecting_plan(node, deps) {
            Some(plan) => {
                render_wrapper_children::<L>(node, &mut context, loader, &plan, &mut children)?
            }
            None => render_effectful_node_output::<L, String>(node, &mut context, loader)?,
        };
        crate::model_bindings::end_node(mark);
        rendered.html.push_str(&fragment);
        rendered
            .children
            .push(children.map(|c| c.fingerprinted(&fragment)));
        rendered.fragments.push(fragment);
    }
    rendered.children = drop_empty(rendered.children);
    Ok(rendered)
}

/// A page with no cached wrapper keeps no per-node slots for one (the
/// retained-memory report counts them, #3998).
fn drop_empty(children: ChildFragmentCache) -> ChildFragmentCache {
    if children.iter().all(Option::is_none) {
        Vec::new()
    } else {
        children
    }
}

/// The cached fragments of one top-level wrapper's children (#4315).
///
/// Built when the wrapper renders, stored beside its top-level fragment, and
/// consulted the next time the wrapper re-renders: a child whose own
/// dependencies did not change is reused instead of re-rendered. Only the
/// children worth reusing keep a fragment (`None` for literal text and other
/// dependency-free children, which re-render for the price of a copy, and for
/// `"*"` children, which always re-render).
///
/// The entry records the top-level fragment it was rendered with (its length
/// and hash). An entry is used only while the stored top-level fragment is
/// still that one, so a cache the caller replaced or cleared without
/// clearing this one can never serve children of a different render.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ChildFragments {
    /// The body these children belong to (see `WrapperChildDeps::bodies`).
    branch: u8,
    parent_len: usize,
    parent_hash: u64,
    fragments: Vec<Option<String>>,
}

/// One `Option<ChildFragments>` per top-level node, parallel to the fragment
/// cache; `None` for a node that is not a cached wrapper (#4315).
pub type ChildFragmentCache = Vec<Option<ChildFragments>>;

fn fragment_hash(fragment: &str) -> u64 {
    use std::hash::{Hash, Hasher};
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    fragment.hash(&mut hasher);
    hasher.finish()
}

impl ChildFragments {
    fn fingerprinted(mut self, parent: &str) -> Self {
        self.parent_len = parent.len();
        self.parent_hash = fragment_hash(parent);
        self
    }

    /// Was this entry rendered with the top-level fragment `parent`?
    pub fn belongs_to(&self, parent: &str) -> bool {
        self.parent_len == parent.len() && self.parent_hash == fragment_hash(parent)
    }

    pub(crate) fn fingerprinted_pub(self, parent: &str) -> Self {
        self.fingerprinted(parent)
    }

    /// Heap bytes this entry holds, for the retained-memory report (#3998).
    pub fn retained_bytes(&self) -> usize {
        self.fragments.capacity() * std::mem::size_of::<Option<String>>()
            + self
                .fragments
                .iter()
                .flatten()
                .map(String::capacity)
                .sum::<usize>()
    }
}

/// What [`render_nodes_partial_with_children`] and
/// [`render_nodes_collecting_with_children`] return.
#[derive(Debug, Default)]
pub struct PartialRender {
    pub html: String,
    /// One fragment per top-level node; they concatenate to `html`.
    pub fragments: Vec<String>,
    /// The per-child cache for the next partial render (#4315).
    pub children: ChildFragmentCache,
    /// Indices of the top-level nodes that were re-rendered.
    pub changed: Vec<usize>,
}

/// How one top-level wrapper renders its children (#4315).
struct ChildPlan<'a> {
    /// The wrapper's per-child dependencies; `None` renders and keeps every
    /// child (no dependency information).
    deps: Option<&'a crate::parser::WrapperChildDeps>,
    /// `None` in a collecting render: every child renders.
    changed_keys: Option<&'a HashSet<String>>,
    /// The entry from the previous render, already checked against the
    /// cached top-level fragment.
    cached: Option<&'a ChildFragments>,
    /// The partial renderer's sibling latch as it stood BEFORE this wrapper:
    /// an earlier node may have bound a name a child reads.
    latch: bool,
}

/// A collecting render renders every child (`changed_keys: None` makes every
/// child stale) but still uses the deps to keep only reusable children.
fn collecting_plan<'a>(
    node: &Node,
    deps: Option<&'a crate::parser::WrapperChildDeps>,
) -> Option<ChildPlan<'a>> {
    is_child_cached_wrapper(node).then_some(ChildPlan {
        deps,
        changed_keys: None,
        cached: None,
        latch: true,
    })
}

fn is_child_cached_wrapper(node: &Node) -> bool {
    matches!(
        node.unlocated(),
        Node::If { .. } | Node::With { .. } | Node::Block { .. }
    )
}

/// Render one top-level `{% if %}` / `{% with %}` / `{% block %}` child by
/// child against its fragment cache (#4315), filling `out` with the
/// children's fragments for the next render.
///
/// The wrapper itself (the condition, the `{% with %}` operands, the `dj-if`
/// boundary markers) always renders; that is the point of the call. A child
/// re-renders under the same rule [`render_nodes_partial_with_children`]
/// applies to a top-level node, with the latch carried over from the
/// top-level list: when its dependencies are unknown or `"*"`, when one of
/// them changed or is a name the wrapper binds, when an earlier node (top
/// level or a preceding child) may have bound a name, or when there is no
/// cached fragment for it in this branch.
fn render_wrapper_children<L: TemplateLoader>(
    node: &Node,
    context: &mut Context,
    loader: Option<&L>,
    plan: &ChildPlan<'_>,
    out: &mut Option<ChildFragments>,
) -> Result<String> {
    // The same frame `render_effectful_node_output` puts around a located
    // node: its registry namespace, its identity, its error location.
    if let Node::Located {
        nodes,
        span,
        source,
        origin,
        registry_namespace,
        ..
    } = node
    {
        let _namespace = crate::registry_scope::NamespaceGuard::enter(*registry_namespace);
        let previous = context.replace_node_identity(Some((source.as_ptr() as usize, span.0)));
        let rendered = render_wrapper_children::<L>(&nodes[0], context, loader, plan, out);
        context.replace_node_identity(previous);
        return rendered.map_err(|error| {
            error
                .at(Some(*span))
                .with_template_source(source, origin.as_deref().unwrap_or("<unknown source>"))
        });
    }
    let mut body = |children: &[Node], branch: u8, context: &mut Context| -> Result<String> {
        let deps = plan
            .deps
            .and_then(|deps| deps.bodies.get(usize::from(branch)))
            .filter(|deps| deps.len() == children.len());
        let cached = plan
            .cached
            .filter(|cached| cached.branch == branch && cached.fragments.len() == children.len());
        let mut latch = plan.latch;
        let mut output = String::new();
        let mut fragments = Vec::with_capacity(children.len());
        for (j, child) in children.iter().enumerate() {
            let child_deps = deps.and_then(|deps| deps.get(j));
            latch |= child_deps.is_none_or(|d| d.contains("*") && node_may_bind_names(child));
            let reusable = child_deps.and_then(|d| {
                let stale = (latch && !d.is_empty())
                    || d.is_empty()
                    || d.contains("*")
                    || d.iter().any(|dep| {
                        plan.changed_keys.is_none_or(|keys| keys.contains(dep))
                            || plan.deps.is_some_and(|w| w.scoped.contains(dep))
                    });
                if stale {
                    None
                } else {
                    cached.and_then(|cached| cached.fragments[j].as_ref())
                }
            });
            // A child's cached fragment carries no record of the `dj-model`
            // bindings it emitted, so while a recording runs a child that may
            // emit one renders instead (the record is then this render's own,
            // for the branch actually taken; `model_bindings`).
            let reusable = reusable.filter(|_| {
                !(crate::model_bindings::is_recording()
                    && crate::model_bindings::nodes_may_emit_binding(std::slice::from_ref(child)))
            });
            let html = match reusable {
                Some(html) => html.clone(),
                None => render_effectful_node_output::<L, String>(child, context, loader)?,
            };
            output.push_str(&html);
            // Keep what a later render could reuse: a child with known,
            // non-empty, non-wildcard dependencies.
            let keep = child_deps.is_none_or(|d| !d.is_empty() && !d.contains("*"));
            fragments.push(keep.then_some(html));
        }
        *out = Some(ChildFragments {
            branch,
            parent_len: 0,
            parent_hash: 0,
            fragments,
        });
        Ok(output)
    };
    let html = match node {
        Node::If {
            condition,
            true_nodes,
            false_nodes,
            in_tag_context,
            marker_id,
        } => render_if_output(
            condition,
            true_nodes,
            false_nodes,
            *in_tag_context,
            marker_id.as_deref(),
            context,
            &mut body,
        )?,
        Node::With { assignments, nodes } => {
            render_with_output(assignments, nodes, context, &mut body)?
        }
        Node::Block { nodes, .. } => render_block_output(nodes, context, &mut body)?,
        other => render_effectful_node_output::<L, String>(other, context, loader)?,
    };
    // `render_effectful_node_output` clears what the node's operands left in
    // the provenance-flatten buffer; the wrapper's operands are no exception.
    context.take_provenance_flatten();
    Ok(html)
}

/// Can rendering `node` bind a name that a LATER sibling reads (#4124)?
///
/// The partial renderer's latch question, kept apart from "does this node
/// read keys we cannot name" (the `"*"` dependency). Conservative by
/// construction: every node kind not proven binding-free answers `true`,
/// and a container answers `true` when anything inside it does — Django's
/// `{% if %}` renders its body in the enclosing context, so an
/// `{% if %}{% url 'x' as u %}{% endif %}` binds `u` for what follows.
///
/// Binding-free leaves: plain text and variables, and an inline custom tag
/// whose handler either cannot return bindings at all, or declared
/// `BINDS_ONLY_AS_VAR` and is used without an `as` operand.
pub fn node_may_bind_names(node: &Node) -> bool {
    let any = |nodes: &[Node]| nodes.iter().any(node_may_bind_names);
    match node {
        Node::Located {
            nodes,
            registry_namespace,
            ..
        } => {
            // Handler flags live in the template's registry namespace, the
            // one the render itself enters for this node.
            let _namespace = crate::registry_scope::NamespaceGuard::enter(*registry_namespace);
            any(nodes)
        }
        Node::Text(_)
        | Node::Variable(..)
        | Node::Comment
        | Node::Load(_)
        | Node::CsrfToken
        | Node::DjustAudio
        | Node::Static(_)
        | Node::Now(_)
        | Node::TemplateTag(_)
        | Node::InlineIf { .. } => false,
        Node::WidthRatio { asvar, .. } | Node::FirstOf { asvar, .. } => asvar.is_some(),
        // Moves a cycle's position; it binds no name.
        Node::ResetCycle { .. } => false,
        Node::Cycle { name, .. } => name.is_some(),
        Node::CustomTag { name, args } => {
            if !crate::registry::tag_handler_returns_bindings(name) {
                false
            } else if crate::registry::tag_handler_binds_only_as_var(name) {
                // Any `as` operand at all, not only Django's `bits[-2]`:
                // a false positive costs a re-render, a false negative a
                // stale page.
                args.iter().any(|arg| arg == "as")
            } else {
                true
            }
        }
        Node::BlockCustomTag { name, children, .. } => {
            crate::registry::block_handler_returns_bindings(name) || any(children)
        }
        Node::If {
            true_nodes,
            false_nodes,
            ..
        } => any(true_nodes) || any(false_nodes),
        Node::For {
            nodes, empty_nodes, ..
        } => any(nodes) || any(empty_nodes),
        Node::IfChanged {
            nodes, else_nodes, ..
        } => any(nodes) || any(else_nodes),
        Node::BlockSuperScope { super_nodes, nodes } => any(super_nodes) || any(nodes),
        Node::Block { nodes, .. }
        | Node::With { nodes, .. }
        | Node::Spaceless { nodes }
        | Node::AutoEscape { nodes, .. }
        | Node::Filter { nodes, .. } => any(nodes),
        // Context-mutating or not statically knowable: an assign tag, a
        // raw-block bridge, an include (the included template is not in
        // view here), partials, cycle resets, locale scopes, an unknown tag.
        Node::AssignTag { .. }
        | Node::RawBlockCustomTag { .. }
        | Node::Include { .. }
        | Node::PartialCall { .. }
        | Node::PartialDef { .. }
        | Node::Extends(_)
        | Node::UnsupportedTag { .. }
        | Node::Language { .. }
        | Node::Timezone { .. }
        | Node::Localize { .. }
        | Node::LocalTime { .. } => true,
    }
}

/// Partial render: only re-render nodes whose deps overlap `changed_keys`.
///
/// Returns `(full_html, new_fragments, changed_indices)`.
/// Nodes whose deps are disjoint from `changed_keys` reuse their cached HTML.
/// Without a per-child cache; see [`render_nodes_partial_with_children`].
pub fn render_nodes_partial<L: TemplateLoader>(
    nodes: &[Node],
    node_deps: &[HashSet<String>],
    context: &Context,
    loader: Option<&L>,
    changed_keys: &HashSet<String>,
    node_html_cache: &[String],
) -> Result<(String, Vec<String>, Vec<usize>)> {
    let rendered = render_nodes_partial_with_children(
        nodes,
        node_deps,
        context,
        loader,
        changed_keys,
        node_html_cache,
        ChildCacheInput::default(),
    )?;
    Ok((rendered.html, rendered.fragments, rendered.changed))
}

/// The per-child half of the partial render's input (#4315).
#[derive(Clone, Copy, Debug, Default)]
pub struct ChildCacheInput<'a> {
    /// `parser::extract_wrapper_child_deps` of the same node list.
    pub deps: &'a [Option<crate::parser::WrapperChildDeps>],
    /// The previous render's [`PartialRender::children`].
    pub fragments: &'a [Option<ChildFragments>],
}

/// Partial render with a per-child fragment cache inside top-level
/// `{% if %}` / `{% with %}` / `{% block %}` bodies (#4315).
///
/// A top-level node is reused or re-rendered as before. A wrapper that
/// re-renders (its condition read a changed key, or it contains a `"*"`
/// child such as a custom tag or an `{% include %}`) now renders its body
/// child by child: a child whose own dependencies did not change reuses its
/// fragment from the previous render, so a `{% for %}` nested in
/// `{% if show %}` is not redrawn when only a sibling's key changed.
/// A wrapper reused whole keeps its child entry for a later render.
pub fn render_nodes_partial_with_children<L: TemplateLoader>(
    nodes: &[Node],
    node_deps: &[HashSet<String>],
    context: &Context,
    loader: Option<&L>,
    changed_keys: &HashSet<String>,
    node_html_cache: &[String],
    children: ChildCacheInput<'_>,
) -> Result<PartialRender> {
    let mut context = context.clone();
    let mut rendered = PartialRender {
        html: String::new(),
        fragments: Vec::with_capacity(nodes.len()),
        children: Vec::with_capacity(nodes.len()),
        changed: Vec::new(),
    };
    let mut context_may_have_changed = false;
    for (i, node) in nodes.iter().enumerate() {
        let latch_before = context_may_have_changed;
        // A wildcard node READS keys we cannot name, so it always re-renders
        // itself. Only a node that may also BIND names (an assign tag, an
        // `as <var>` form, a bridged tag that may write the context, an
        // include, …) can change what later siblings read; those effects
        // cannot be inferred from the caller's changed input keys, so the
        // following dynamic nodes re-evaluate. An inline `{% url %}` /
        // `{% static %}` / `{% now %}` / simple tag without `as` reads
        // unknown keys but binds nothing, and no longer latches (#4124).
        // Literal text remains reusable either way.
        context_may_have_changed |= node_deps
            .get(i)
            .is_none_or(|deps| deps.contains("*") && node_may_bind_names(node));
        let needs_render = node_deps.get(i).is_none_or(|deps| {
            (context_may_have_changed && !deps.is_empty())
                || deps.contains("*")
                || i >= node_html_cache.len()
                || deps.iter().any(|dep| changed_keys.contains(dep))
        });
        // The previous render's children of this node, if they belong to the
        // cached fragment they would be reused under.
        let previous = children
            .fragments
            .get(i)
            .and_then(Option::as_ref)
            .filter(|entry| {
                node_html_cache
                    .get(i)
                    .is_some_and(|parent| entry.belongs_to(parent))
            });
        let (html, child_entry) = if !needs_render {
            crate::model_bindings::reuse_node(i);
            (node_html_cache[i].clone(), previous.cloned())
        } else {
            rendered.changed.push(i);
            let mark = crate::model_bindings::begin_node();
            let rendered_node = if is_child_cached_wrapper(node) {
                let plan = ChildPlan {
                    deps: children.deps.get(i).and_then(Option::as_ref),
                    changed_keys: Some(changed_keys),
                    cached: previous,
                    latch: latch_before,
                };
                let mut entry = None;
                let html =
                    render_wrapper_children::<L>(node, &mut context, loader, &plan, &mut entry)?;
                let entry = entry.map(|entry| entry.fingerprinted(&html));
                (html, entry)
            } else {
                (
                    render_effectful_node_output::<L, String>(node, &mut context, loader)?,
                    None,
                )
            };
            crate::model_bindings::end_node(mark);
            rendered_node
        };
        rendered.html.push_str(&html);
        rendered.fragments.push(html);
        rendered.children.push(child_entry);
    }
    rendered.children = drop_empty(rendered.children);
    Ok(rendered)
}

/// Render one top-level node for split-aware collecting render (#4527).
pub(crate) fn render_one_collecting_node<L: TemplateLoader>(
    node: &Node,
    deps: Option<&crate::parser::WrapperChildDeps>,
    context: &mut Context,
    loader: Option<&L>,
    children_out: &mut Option<ChildFragments>,
) -> Result<String> {
    match collecting_plan(node, deps) {
        Some(plan) => render_wrapper_children::<L>(node, context, loader, &plan, children_out),
        None => render_effectful_node_output::<L, String>(node, context, loader),
    }
}

/// Render one dynamic top-level node for split-aware partial render (#4527).
#[allow(clippy::too_many_arguments)]
pub(crate) fn render_one_partial_node<L: TemplateLoader>(
    node: &Node,
    deps: Option<&crate::parser::WrapperChildDeps>,
    changed_keys: &HashSet<String>,
    previous: Option<&ChildFragments>,
    latch_before: bool,
    context: &mut Context,
    loader: Option<&L>,
) -> Result<(String, Option<ChildFragments>)> {
    if is_child_cached_wrapper(node) {
        let plan = ChildPlan {
            deps,
            changed_keys: Some(changed_keys),
            cached: previous,
            latch: latch_before,
        };
        let mut entry = None;
        let out = render_wrapper_children::<L>(node, context, loader, &plan, &mut entry)?;
        let entry = entry.map(|entry| entry.fingerprinted(&out));
        Ok((out, entry))
    } else {
        Ok((
            render_effectful_node_output::<L, String>(node, context, loader)?,
            None,
        ))
    }
}

pub(crate) fn node_may_bind_names_pub(node: &Node) -> bool {
    node_may_bind_names(node)
}

/// No-op loader for when no loader is provided
struct NoOpLoader;

impl TemplateLoader for NoOpLoader {
    fn shared_handle(&self) -> std::sync::Arc<dyn TemplateLoader + Send + Sync> {
        std::sync::Arc::new(NoOpLoader)
    }

    fn load_template(&self, _name: &str) -> Result<Vec<Node>> {
        Err(DjangoRustError::TemplateError(
            "Template loader not configured".to_string(),
        ))
    }
}

impl std::fmt::Debug for dyn TemplateLoader + Send + Sync {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("<TemplateLoader>")
    }
}

/// A SIZED [`TemplateLoader`] over an owned handle (#2710).
///
/// `render_nodes_with_loader_mut<L: TemplateLoader>` takes `L` under an
/// implicit `Sized` bound, so a bare `&dyn TemplateLoader` cannot be passed.
/// Relaxing that bound to `?Sized` would touch every generic signature in
/// this module for one call site; this delegates instead, so the deferred
/// `{{ block.super }}` render reaches the same loader the enclosing render
/// used — INCLUDING its `load_template_cached` override, which is what keeps
/// the `{% for %}` loop-render cache's cross-render node identity (#2074).
struct SharedLoader(std::sync::Arc<dyn TemplateLoader + Send + Sync>);

impl TemplateLoader for SharedLoader {
    fn shared_handle(&self) -> std::sync::Arc<dyn TemplateLoader + Send + Sync> {
        std::sync::Arc::clone(&self.0)
    }

    fn shares_include_nodes(&self, name: &str) -> bool {
        self.0.shares_include_nodes(name)
    }

    fn load_template(&self, name: &str) -> Result<Vec<Node>> {
        self.0.load_template(name)
    }

    fn template_origin(&self, name: &str) -> Option<String> {
        self.0.template_origin(name)
    }

    fn load_template_skipping(
        &self,
        name: &str,
        skip: &[String],
    ) -> Result<(Vec<Node>, Option<String>)> {
        self.0.load_template_skipping(name, skip)
    }

    fn load_template_cached(&self, name: &str) -> Result<std::sync::Arc<[Node]>> {
        self.0.load_template_cached(name)
    }
}

/// The parent body of one `{{ block.super }}` scope, unrendered (#2710).
///
/// Owns everything the render needs, because it outlives the borrow the
/// `Node::BlockSuperScope` arm holds: the resolver that runs it
/// (`Context::resolve`) has only `&Context`, and `Context` has no lifetime to
/// carry `&[Node]` / `&L` on. The nodes are cloned once per scope ENTRY —
/// only a template whose child body mentions `block.super` builds one of
/// these nodes at all (`inheritance::nodes_reference_block_super` gates its
/// construction), and the clone replaces a full parent RENDER, so it is
/// cheaper than what it displaces.
#[derive(Debug)]
struct DeferredBlockSuper {
    super_nodes: std::sync::Arc<Vec<Node>>,
    /// `None` when the render was started without a loader — the
    /// `NoOpLoader` case, where an `{% include %}` inside the parent body
    /// refuses exactly as it does anywhere else in that render.
    loader: Option<std::sync::Arc<dyn TemplateLoader + Send + Sync>>,
}

impl DeferredBlockSuper {
    fn render_output<R: RenderOutput>(&self, ctx: &Context) -> Result<R> {
        // A CLONE of the live context, not a scope push on it, because the
        // resolver hands us `&Context` and the render needs `&mut`. The two
        // are equivalent for what Django does here: `BlockNode.render` wraps
        // the body in `with context.push()`, so the parent's own bindings do
        // not escape either way, and everything Django keeps ACROSS that push
        // — `render_context`, where `{% cycle %}` and `{% ifchanged %}` state
        // lives — is behind an `Arc` on `Context` and is SHARED by the clone.
        // That sharing is load-bearing rather than incidental: a parent
        // containing `{% cycle 'a' 'b' %}` referenced twice renders `a-b` on
        // both engines, and a per-render copy would answer `a-a`.
        //
        // The clone is DISARMED first, so a `{{ block.super }}` inside the
        // parent body — reachable only when that body is not itself a
        // `BlockSuperScope`, i.e. when there is no further ancestor —
        // resolves to nothing instead of re-entering this same parent
        // forever. Django's `BlockNode.super()` answers `''` at that point
        // for the same reason. A REAL grandparent arrives as a nested
        // `Node::BlockSuperScope` inside `super_nodes` and arms its own
        // source when it renders, so multi-level inheritance is the recursion
        // rather than a special case.
        let mut scoped = ctx.clone();
        scoped.disarm_block_super();
        match &self.loader {
            Some(handle) => {
                let loader = SharedLoader(std::sync::Arc::clone(handle));
                scoped.with_scope(|inner| {
                    render_nodes_output::<SharedLoader, R>(&self.super_nodes, inner, Some(&loader))
                })
            }
            None => scoped.with_scope(|inner| {
                render_nodes_output::<NoOpLoader, R>(&self.super_nodes, inner, None::<&NoOpLoader>)
            }),
        }
    }
}

impl djust_core::context::BlockSuperSource for DeferredBlockSuper {
    fn render_block_super(&self, ctx: &Context) -> Result<String> {
        self.render_output::<String>(ctx)
    }
    fn render_block_super_authored(
        &self,
        ctx: &Context,
    ) -> Result<djust_core::context::AuthoredOutput> {
        let rendered = self.render_output::<crate::provenance::Rendered>(ctx)?;
        Ok(rendered.into_authored_output())
    }
}

/// The context map to hand a PYTHON-BRIDGED tag, with `block.super` deferred
/// behind a lazy object when one is armed (#2710, #2918).
///
/// #2710 defers the parent render to the moment an expression resolves
/// `block.super`, which works for every operand channel the RENDERER owns
/// because they all end in `Context::resolve`. One boundary is not the
/// renderer's: a bridged tag receives the context as a FLAT MAP
/// ([`djust_core::Context::to_hashmap`]) and Django's own Python code then
/// resolves against that map — `{% blocktranslate with s=block.super %}` is
/// the shape that finds it.
///
/// A map has nothing to defer behind, so `block` in it is a [`LazyBlock`]
/// (`djust_core`) rather than a rendered string: the parent runs when the
/// tag READS `super`, once per read, and not at all for a tag that never
/// does. Django's context carries the `BlockNode` and `super()` is a method,
/// so this is the same shape — the parent's own side effects now run exactly
/// as often as Django's. The earlier version rendered the parent for every
/// bridged call made inside an overriding block (60 handler calls against 12
/// in #2916's probe).
///
/// The ONE statement of that rule, read by every `to_hashmap()` caller,
/// because a second copy is #1646 and the sites are seven
/// (`the_python_bridge_has_exactly_the_callers_it_claims` pins the SET, not
/// a floor). Costs nothing when nothing is armed. Armed is wider than "inside
/// a block that names `block.super`": every inherited block of an extending
/// template is wrapped in a (possibly empty-parent) scope, so a bridged call
/// anywhere inside `{% extends %}` pays for one `LazyBlock`.
///
/// A user binding named `block` (a `{% for block in … %}` variable) is left
/// alone: the lazy object replaces only the scope's own, EMPTY `block`.
fn bridged_context_map(context: &Context) -> Result<BridgedContextMap> {
    let mut map = context.to_hashmap();
    // #3773: the typed-operand channel is the engine's. See `TYPED_ARGS_KEY`.
    map.remove(TYPED_ARGS_KEY);
    let mut guard = None;
    if let Some((lazy_block, lazy_guard)) = context.lazy_block_value()? {
        let scope_block =
            matches!(map.get("block"), Some(Value::Object(fields)) if fields.is_empty());
        if scope_block {
            map.insert("block".to_string(), lazy_block);
            guard = Some(lazy_guard);
        }
    }
    Ok(BridgedContextMap { map, _guard: guard })
}

/// The flat map a bridged tag is called with, plus the [`LazyBlockGuard`] that
/// ends the lazy `block`'s snapshot when this drops — after the call, on every
/// path. Derefs to the map, so callers pass `&context_map` as before.
struct BridgedContextMap {
    map: std::collections::HashMap<String, Value>,
    _guard: Option<djust_core::LazyBlockGuard>,
}

impl std::ops::Deref for BridgedContextMap {
    type Target = std::collections::HashMap<String, Value>;
    fn deref(&self) -> &Self::Target {
        &self.map
    }
}

/// `{% if %}` with the body render supplied by the caller (#4315).
///
/// The one statement of the arm: [`render_node_output`] renders the body that
/// fires as a plain node list, and the partial renderer renders it child by
/// child against its per-child fragment cache (`render_wrapper_children`).
/// `render_body` gets the branch that fires, `0` for the true body and `1`
/// for the false one.
fn render_if_output<R: RenderOutput>(
    condition: &str,
    true_nodes: &[Node],
    false_nodes: &[Node],
    in_tag_context: bool,
    marker_id: Option<&str>,
    context: &mut Context,
    mut render_body: impl FnMut(&[Node], u8, &mut Context) -> Result<R>,
) -> Result<R> {
    let condition_result = evaluate_condition_for_if(condition, context)?;
    // Condition operands are evaluated but their bytes are not emitted.
    context.take_provenance_flatten();
    // #2519: the plain-backend path (and the engine built without the
    // `liveview` feature) renders `{% if %}` exactly as Django does —
    // no placeholder, no boundary pair. One switch for both forms.
    let markers = dj_if_markers_enabled(context);

    // Render the body that fires (truthy/falsy branch).
    let mut body = if condition_result {
        render_body(true_nodes, 0, context)?
    } else if false_nodes.is_empty() {
        if in_tag_context || !markers {
            // Inside an HTML attribute value: a comment node would produce
            // malformed HTML (e.g. class="btn <!--dj-if-->"). Emit empty
            // string instead. Fix for issue #380. Same answer when
            // markers are off (#2519).
            R::default()
        } else if !nodes_contain_elements(true_nodes) && !nodes_contain_elements(false_nodes) {
            // Pure-text conditional with no else: keep the legacy
            // single-comment placeholder (issue #295 / DJE-053).
            // Element-bearing branches drop into the dj-if pair
            // path below, which serves the same sibling-stability
            // role (closing tag adjacent to opening).
            R::context_neutral("<!--dj-if-->".to_string())
        } else {
            // Element-bearing if with no else and false condition:
            // emit empty body inside the wrapping pair below.
            R::default()
        }
    } else {
        render_body(false_nodes, 1, context)?
    };
    if R::TRACKED && body.has_origin() {
        body.identify(if condition_result { "then" } else { "else" });
    }

    // Decide whether to wrap in `<!--dj-if id="if-N"-->` /
    // `<!--/dj-if-->` boundary markers. Wrap iff:
    //   - NOT in an HTML attribute context (comments would
    //     break attribute strings, issue #380).
    //   - At least one branch is element-bearing (text-only
    //     conditionals don't need keyed boundaries — text
    //     positions are sibling-stable already).
    //   - The parser assigned a marker_id (production
    //     templates always go through `parser::parse()`
    //     which assigns IDs in document order).
    //
    // Foundation 1 of 3 toward issue #1358 (keyed VDOM diff
    // for conditional subtrees, re-open of #256 Option A).
    // Iter 2 (client patch applier) and Iter 3 (Rust VDOM
    // differ) follow in subsequent PRs. The markers are
    // metadata only — browsers ignore HTML comments — so
    // this iter is zero-observable-behavior.
    if markers
        && !in_tag_context
        && (nodes_contain_elements(true_nodes) || nodes_contain_elements(false_nodes))
    {
        if let Some(id) = marker_id {
            // Append the per-iteration loop path (#1832) so an
            // `{% if %}` rendered inside a `{% for %}` gets a UNIQUE
            // id per iteration (the parser-assigned `if-<hash>-N` is
            // the SAME compile-time ordinal for every iteration, so
            // without this suffix the id is duplicated N times,
            // producing unpairable MoveSubtree patches on re-render).
            // Outside any loop the path is absent/empty, so the id is
            // unchanged `if-<hash>-N` (backward compatible). Inside a
            // loop iteration the open marker becomes
            // `if-<hash>-N-<path>` (e.g. `if-<hash>-0-0`); the close
            // marker stays `<!--/dj-if-->` (it carries no id). The id
            // is treated as an opaque string by the Rust differ and
            // the JS client — neither parses the `-N` structure.
            //
            // The path is a `Context` FIELD the `{% for %}` arm writes,
            // never a context key (#2529): a user context key of the old
            // name `__djust_if_loop_path` was interpolated raw here and
            // forged live markup. The accessor's grammar is `(-<digits>)*`.
            //
            // The per-instance namespace (#2686) is the same idea on
            // the instance axis: `id` is derived from the template
            // SOURCE, so two `template_name` LiveComponent instances of
            // one class — each a fresh `RustLiveView` whose counter
            // restarts at 0 — emit the identical `if-<hash>-0` into one
            // parent buffer, and the client resolves subtree patches by
            // FIRST match. Also a `Context` FIELD with a validated
            // grammar (`[A-Za-z0-9_]*`) for the #2529 reason. Empty for
            // every non-component render, so ids are unchanged there.
            let namespace = context.dj_if_id_namespace();
            let namespace = if namespace.is_empty() {
                String::new()
            } else {
                format!("-{namespace}")
            };
            // The include-site path (#2689) is the same idea again,
            // on the third axis: two `{% include %}`s of one fragment
            // in one page render the same parsed template into one
            // buffer, so both emit `if-<hash>-0`. Segments are
            // `-i<hex>_<n>`, disjoint from the loop path's pure-digit
            // segments, so the two concatenate unambiguously.
            let include_path = context.dj_if_include_path();
            let loop_path = context.dj_if_loop_path();
            let mut wrapped = R::context_neutral(format!(
                "<!--dj-if id=\"{id}{namespace}{include_path}{loop_path}\"-->"
            ));
            wrapped.append(&body);
            wrapped.append(&R::context_neutral("<!--/dj-if-->".to_owned()));
            return Ok(wrapped);
        }
    }

    Ok(body)
}

/// `{% with %}` with the body render supplied by the caller (#4315); see
/// [`render_if_output`].
fn render_with_output<R: RenderOutput>(
    assignments: &[(String, String)],
    nodes: &[Node],
    context: &mut Context,
    mut render_body: impl FnMut(&[Node], u8, &mut Context) -> Result<R>,
) -> Result<R> {
    // Resolve all operands before introducing any of the new names.
    let mut bindings = Vec::new();
    let mut pending = Vec::new();
    for (name, expression) in assignments {
        let (value, safe) = get_value_safe(expression, context)?;
        bindings.push((
            name.clone(),
            value,
            safe,
            R::TRACKED && expression_is_literal(expression, context),
            captured_expression(expression, context),
        ));
        if let Some(path) = bare_dotted_path(expression) {
            pending.push((name.clone(), context.alias_path(path)));
        }
    }
    let bound: Vec<&str> = assignments.iter().map(|(name, _)| name.as_str()).collect();
    context.with_scope(|inner| {
        for (name, value, safe, literal, capture) in bindings {
            inner.bind(name.clone(), value, safe);
            if literal {
                inner.mark_template_literal(&name);
            }
            if let Some(capture) = capture {
                inner.mark_captured_literals(&name, capture);
            }
        }
        register_binding_aliases(inner, pending, &bound);
        render_body(nodes, 0, inner)
    })
}

/// `{% block %}` with the body render supplied by the caller (#4315); see
/// [`render_if_output`].
fn render_block_output<R: RenderOutput>(
    nodes: &[Node],
    context: &mut Context,
    mut render_body: impl FnMut(&[Node], u8, &mut Context) -> Result<R>,
) -> Result<R> {
    context.with_scope(|inner| {
        inner.enter_base_block();
        render_body(nodes, 0, inner)
    })
}

pub fn render_node_output<L: TemplateLoader, R: RenderOutput>(
    node: &Node,
    context: &mut Context,
    loader: Option<&L>,
) -> Result<R> {
    match node {
        Node::Located { .. } => render_effectful_node_output::<L, R>(node, context, loader),
        Node::Text(text) => {
            crate::model_bindings::record_text(text);
            let mut output = R::authored(text);
            if R::TRACKED {
                output.loop_identity(context);
            }
            Ok(output)
        }

        Node::Variable(var_name, filter_specs, in_attr) => {
            let mut super_value = None;
            let mut super_context = None;
            if R::TRACKED && var_name == "block.super" && context.get(var_name).is_none() {
                if let Some(output) = context.render_armed_block_super_authored()? {
                    if filter_specs.is_empty() {
                        return Ok(R::from_authored_output(output));
                    }
                    super_value = Some(Value::SafeString(output.0.clone()));
                    super_context = Some(output);
                }
            }

            // A LITERAL is decided before any lookup, exactly as Django does
            // it (#2376). `Variable.__init__` runs at COMPILE time and a
            // quoted or numeric token never becomes a `lookups` tuple at all,
            // so a context key spelled `5` does NOT shadow `{{ 5 }}` — Django
            // renders `5` there, and measured against 5.2.16 djust rendered
            // the key's value. This arm had NO literal handling of any kind,
            // which is why `{{ "hello" }}`, `{{ 5 }}` and `{{ 5.5 }}` all
            // resolved through the context, missed, and rendered EMPTY.
            //
            // The bool is the grant: `Variable.__init__` `mark_safe`s the
            // quoted branch, so `{{ "<b>" }}` is live markup in Django. It
            // SEEDS the filter chain below rather than being OR-ed in at the
            // end, so `{{ "<b>"|upper }}` re-taints and comes out escaped —
            // which is what Django does, `upper` being `is_safe=False`.
            //
            // `resolve` (the miss path) tries the normal value-stack first,
            // then falls back to `getattr` on any Py<PyAny> sidecar attached
            // to the context (e.g. Django model instances). The `?`
            // propagates exceptions raised inside an auto-called method
            // (ADR-024 Django parity); lookup misses stay `Ok((None).into())`.
            let literal = django_literal(var_name);
            let literal_safe = literal.as_ref().is_some_and(|(_, safe)| *safe);
            // Captured BEFORE the move below: a literal is never a failed
            // lookup, so `string_if_invalid` must not fire for one.
            let was_literal = literal.is_some();
            let mut value = match literal {
                Some((value, _)) => value,
                None => match super_value {
                    Some(value) => value,
                    None => context.resolve(var_name)?.unwrap_or(Value::Missing),
                },
            };

            // Django's `string_if_invalid` (#2517). A NON-empty setting is
            // returned for a failed lookup and RETURNS — the filter chain
            // never runs, which is why `{{ missing|default:"Foo" }}` renders
            // the invalid marker rather than `Foo`. A literal is never a
            // failed lookup, so it is excluded.
            if matches!(value, Value::Missing) && !was_literal {
                if let Some(marker) = context.string_if_invalid_for(var_name) {
                    // Emitted through the same escape decision the arm's tail
                    // makes: Django puts the marker through
                    // `render_value_in_context`, which applies
                    // `conditional_escape` like any other value.
                    return Ok((if !context.autoescape() {
                        marker
                    } else if *in_attr {
                        filters::html_escape_attr(&marker)
                    } else {
                        filters::html_escape(&marker)
                    })
                    .into());
                }
            }

            // Apply filters (pass context so date/time can read DATE_FORMAT etc.)
            //
            // `runtime_safe` tracks whether the LAST filter produced a runtime
            // ``SafeString`` (Django ``mark_safe`` / ``__html__``). A later
            // plain-returning filter re-taints it (resets to false), matching
            // Django's final-value escape semantics (#1660).
            //
            // SEEDED with the context's own safety, and fed forward through the
            // chain, because Django's rule reads the filter's INPUT (#2274).
            // The seed is why `{{ p|safe|lower }}` stays live and why
            // `{{ marked_safe_in_the_view|lower }}` does too — and, in the
            // other direction, why `{{ marked_safe_in_the_view|upper }}` is now
            // ESCAPED: `upper` is registered `is_safe=False` in Django
            // precisely because upper-casing `&lt;` yields `&LT;`, which every
            // browser still decodes to `<`.
            //
            // A quoted literal seeds it TRUE, and does so INSTEAD of the
            // context lookup rather than in addition to it (#2376): the token
            // is not a name, so `is_safe(name)` has nothing to answer about
            // and OR-ing the two would be a second mechanism shadowing the
            // first. `literal_safe` is false for a NUMBER — Django marks only
            // the quoted branch.
            let mut runtime_safe = if literal_safe || value.is_safe_string() {
                true
            } else {
                context.is_safe(var_name)
            };
            // Django's item granularity, seeded from the CONTEXT (#2287).
            // A view passing `[mark_safe(x), …]` has marked the ITEMS and not
            // the list, so `is_safe` above answers `false` for the container
            // while `join` / `unordered_list` must still emit each item live.
            // `Context::items_are_safe` is where every narrowing that keeps
            // this from out-permitting Django lives — read its doc comment
            // before widening it. Seeded `false` for anything that is not a
            // fully-marked sequence, which is the escaping direction.
            let mut items_safe = context.items_are_safe(var_name);
            let captured = if R::TRACKED {
                super_context
                    .as_ref()
                    .map(|output| output.3.clone())
                    .or_else(|| context.captured_literals(var_name))
            } else {
                None
            };
            let mut literal_blocked = captured.as_ref().is_some_and(|capture| capture.blocked);
            let mut blank_value =
                captured
                    .as_ref()
                    .and_then(|c| c.blank_html.clone())
                    .map(|text| {
                        (
                            Value::String(text),
                            filters::InputSafety {
                                container: runtime_safe,
                                items: items_safe,
                            },
                        )
                    });
            let mut literal_value =
                captured
                    .clone()
                    .and_then(|capture| capture.html)
                    .map(|literal| {
                        (
                            Value::String(literal),
                            filters::InputSafety {
                                container: runtime_safe,
                                items: items_safe,
                            },
                        )
                    });
            for (filter_name, arg) in filter_specs {
                // Strip quotes from literal filter args at render time —
                // the parser preserves quotes so the dep-tracking
                // extractor can tell literals from bare identifiers
                // (issue #787). The quoting hint is preserved so the
                // custom-filter fallback (#1121) knows whether a bare
                // identifier should be context-resolved.
                let original = arg.as_deref();
                let arg_was_quoted = original.map(is_quoted_arg).unwrap_or(false);
                let unescaped = original.map(crate::parser::unescape_filter_arg_literal);
                let stripped = unescaped.as_deref();
                let replay = replayable_filter(filter_name, original, context);
                let (new_value, produced_safe) = filters::apply_filter_with_projections(
                    filter_name,
                    &value,
                    stripped,
                    Some(context),
                    arg_was_quoted,
                    // Django's `needs_autoescape` input term (#2284), widened to
                    // its two granularities (#2283). Read BEFORE the assignment
                    // below, so both fields describe the value going IN — the
                    // same `obj` Django's `isinstance(obj, SafeData)` reads,
                    // plus whether its ELEMENTS are the ones marked.
                    filters::InputSafety {
                        container: runtime_safe,
                        items: items_safe,
                    },
                    // Django's `needs_autoescape` OTHER term (#2556): the
                    // surrounding `{% autoescape %}` policy.
                    context.autoescape(),
                    if replay { literal_value.as_mut() } else { None },
                    if replay { blank_value.as_mut() } else { None },
                )?;
                if !replay
                    && literal_value
                        .as_ref()
                        .is_some_and(|(literal, _)| !literal.to_string().is_empty())
                    && new_value.to_string() != value.to_string()
                {
                    literal_value = None;
                    blank_value = None;
                    literal_blocked = true;
                }
                value = new_value;
                // Captured BEFORE the reassignment below: both rules read the
                // safety of the value that went IN, and the item rule reads it
                // after `runtime_safe` has already been overwritten otherwise.
                let input_was_safe = runtime_safe;
                // ASSIGNED, not OR-ed: the LAST filter decides (#2259) — but the
                // value it is assigned FROM includes the previous iteration, which
                // is Django's `isinstance(obj, SafeData)` input term (#2274).
                runtime_safe = filter_output_is_safe(filter_name, produced_safe, input_was_safe);
                // The item granularity, tracked the same way (#2283). Only
                // `join` / `unordered_list` read it; only `safeseq` /
                // `escapeseq` produce it.
                items_safe = filter_output_items_are_safe(filter_name, items_safe, input_was_safe);
            }

            // #2221: localize a bare number on its way into the page, which is
            // exactly where Django does it (`render_value_in_context` calls
            // `localize`). Deliberately NOT in `impl Display for Value`, even
            // though that is where the rendering lives: `Display` is also the
            // lookup key for `{% if x in dict %}` (#2203), so a separator there
            // would turn `1234567` into `1,234,567` and break every such lookup
            // against a dict Python keyed without one.
            //
            // Only `Integer`, `Float` and `Decimal` — a `String` that happens
            // to hold digits is the user's own text, and a filter that already
            // returned a localized string (`floatformat`) must not be localized
            // twice. (`Decimal` since #2214; this comment said "Only Integer
            // and Float" at both sites for six review rounds — the same
            // comment-narrower-than-the-code shape that let the equality
            // widening leak past two reviews.)
            //
            // Applied at BOTH variable-output sites (`Node::Variable` and the
            // inline-if expression), which are byte-identical and were found
            // only by counting the matches rather than by reading the diff.
            let text = localize_if_number(&value)?;

            // Auto-escape unless:
            // 1. |safe is the last filter (matches Django behavior)
            // 2. The variable is marked safe in the context (like Django's SafeData)
            // 3. The LAST filter earned the grant: a built-in that escapes
            //    internally (`SAFE_OUTPUT_FILTERS`), or an `is_safe=True` filter
            //    — built-in OR custom (#1121) — whose INPUT was already safe
            //    (#2274, #2548). A static `is_safe=True` alone never grants it.
            // 4. The final value is a runtime ``SafeString`` — a custom filter
            //    ``mark_safe()``d its result at runtime without the static
            //    ``is_safe=True`` flag (#1660). Additive: only ever marks MORE
            //    values safe, and only when the LAST filter's output is safe.
            // `runtime_safe` now carries the name-based check too, applied
            // per filter rather than as an `any()` over the whole chain — see
            // `filter_output_is_safe`.
            // No trailing `|| context.is_safe(var_name)` any more (#2274): the
            // context flag is now the SEED of the loop above, so a filter can
            // re-taint it exactly as Django's `obj = new_obj` branch does.
            // OR-ing it back here would make the flag un-re-taintable and leave
            // `{{ marked_safe|upper }}` MORE permissive than Django.
            // Row 1 of #2556: `{% autoescape off %}` is an EMIT-time term, OR-ed
            // in HERE and nowhere upstream — `runtime_safe` is exactly what it
            // was, so the flag never becomes a grant a later filter could read.
            let is_safe = runtime_safe || value.string_conversion_is_safe();
            let text = if is_safe || !context.autoescape() {
                text
            } else if *in_attr {
                filters::html_escape_attr(&text)
            } else {
                filters::html_escape(&text)
            };
            context.take_provenance_flatten();
            let literal_output = R::TRACKED
                && ((was_literal && !var_name.starts_with("_("))
                    || context.is_template_literal(var_name))
                && filters_are_literal(filter_specs, context);
            // Replay the same filters over the capture's literal-only run.
            // This drops start-tag authority without retaining stale closers.
            if captured.is_some() {
                // Use the PAGE's final escape decision, not replay safety:
                // escaping an authored closer must erase it in both trees.
                let blank = blank_value.and_then(|(value, _)| {
                    let literal = value.to_string();
                    let escaped = if is_safe || !context.autoescape() {
                        literal.clone()
                    } else if *in_attr {
                        filters::html_escape_attr(&literal)
                    } else {
                        filters::html_escape(&literal)
                    };
                    if escaped != literal && escaping_erases_hiding_context(&literal) {
                        literal_blocked = true;
                        None
                    } else {
                        Some(escaped)
                    }
                });
                let literal = literal_value.and_then(|(value, _)| {
                    let literal = value.to_string();
                    let escaped = if is_safe || !context.autoescape() {
                        literal.clone()
                    } else if *in_attr {
                        filters::html_escape_attr(&literal)
                    } else {
                        filters::html_escape(&literal)
                    };
                    if escaped != literal && escaping_erases_hiding_context(&literal) {
                        literal_blocked = true;
                        None
                    } else {
                        Some(escaped)
                    }
                });
                return Ok(R::captured_projection(
                    text,
                    LiteralOutput {
                        html: if literal_blocked {
                            Some(String::new())
                        } else {
                            literal
                        },
                        blank_html: if literal_blocked {
                            Some(String::new())
                        } else {
                            blank
                        },
                        blank_openings: Vec::new(),
                        openings: Vec::new(),
                        blocked: literal_blocked,
                    },
                ));
            }
            Ok(if literal_output {
                R::context_literal(text)
            } else {
                text.into()
            })
        }

        Node::InlineIf {
            true_expr,
            condition,
            false_expr,
            filters,
        } => {
            let condition_result = evaluate_condition_for_if(condition, context)?;
            context.take_provenance_flatten();
            let expr = if condition_result {
                true_expr.as_str()
            } else {
                false_expr.as_str()
            };

            // `get_value_safe`, not `get_value`: the bool beside the value is
            // what carries a quoted literal's grant (#2376). For every
            // NON-literal expression this arm can see — it never contains a
            // pipe, since the parser puts the filters in `filters` — the bool
            // it returns IS `context.is_safe(expr)`, which is what this line
            // read before, so nothing that resolved through the context
            // changes answer.
            let (mut value, seeded_safe) = get_value_safe(expr, context)?;
            let capture = captured_expression(expr, context);

            // See the Variable arm: track the LAST filter's runtime safeness so
            // a custom filter that ``mark_safe()``s at runtime bypasses escaping
            // (#1660); a later plain filter re-taints. Seeded with the context's
            // own safety so the chain carries Django's input term (#2274).
            let mut runtime_safe = seeded_safe;
            // See the Variable arm: item-level safety, seeded from the context
            // (#2283, #2287) — the second of the three sites.
            let mut items_safe = context.items_are_safe(expr);
            let mut literal_blocked = capture.as_ref().is_some_and(|capture| capture.blocked);
            let mut blank_value = capture
                .as_ref()
                .and_then(|c| c.blank_html.clone())
                .map(|text| {
                    (
                        Value::String(text),
                        filters::InputSafety {
                            container: runtime_safe,
                            items: items_safe,
                        },
                    )
                });
            let mut literal_value =
                capture
                    .clone()
                    .and_then(|capture| capture.html)
                    .map(|literal| {
                        (
                            Value::String(literal),
                            filters::InputSafety {
                                container: runtime_safe,
                                items: items_safe,
                            },
                        )
                    });
            for (filter_name, arg) in filters {
                let original = arg.as_deref();
                let arg_was_quoted = original.map(is_quoted_arg).unwrap_or(false);
                let unescaped = original.map(crate::parser::unescape_filter_arg_literal);
                let stripped = unescaped.as_deref();
                let replay = replayable_filter(filter_name, original, context);
                let (new_value, produced_safe) = filters::apply_filter_with_projections(
                    filter_name,
                    &value,
                    stripped,
                    Some(context),
                    arg_was_quoted,
                    // Django's `needs_autoescape` input term (#2284) — the
                    // second of the three sites, kept in step by construction.
                    filters::InputSafety {
                        container: runtime_safe,
                        items: items_safe,
                    },
                    // Django's `needs_autoescape` OTHER term (#2556): the
                    // surrounding `{% autoescape %}` policy.
                    context.autoescape(),
                    if replay { literal_value.as_mut() } else { None },
                    if replay { blank_value.as_mut() } else { None },
                )?;
                if !replay
                    && literal_value
                        .as_ref()
                        .is_some_and(|(literal, _)| !literal.to_string().is_empty())
                    && new_value.to_string() != value.to_string()
                {
                    literal_value = None;
                    blank_value = None;
                    literal_blocked = true;
                }
                value = new_value;
                // Captured BEFORE the reassignment below: both rules read the
                // safety of the value that went IN, and the item rule reads it
                // after `runtime_safe` has already been overwritten otherwise.
                let input_was_safe = runtime_safe;
                // ASSIGNED, not OR-ed: the LAST filter decides (#2259) — but the
                // value it is assigned FROM includes the previous iteration, which
                // is Django's `isinstance(obj, SafeData)` input term (#2274).
                runtime_safe = filter_output_is_safe(filter_name, produced_safe, input_was_safe);
                // The item granularity, tracked the same way (#2283). Only
                // `join` / `unordered_list` read it; only `safeseq` /
                // `escapeseq` produce it.
                items_safe = filter_output_items_are_safe(filter_name, items_safe, input_was_safe);
            }

            // #2221: localize a bare number on its way into the page, which is
            // exactly where Django does it (`render_value_in_context` calls
            // `localize`). Deliberately NOT in `impl Display for Value`, even
            // though that is where the rendering lives: `Display` is also the
            // lookup key for `{% if x in dict %}` (#2203), so a separator there
            // would turn `1234567` into `1,234,567` and break every such lookup
            // against a dict Python keyed without one.
            //
            // Only `Integer`, `Float` and `Decimal` — a `String` that happens
            // to hold digits is the user's own text, and a filter that already
            // returned a localized string (`floatformat`) must not be localized
            // twice. (`Decimal` since #2214; this comment said "Only Integer
            // and Float" at both sites for six review rounds — the same
            // comment-narrower-than-the-code shape that let the equality
            // widening leak past two reviews.)
            //
            // Applied at BOTH variable-output sites (`Node::Variable` and the
            // inline-if expression), which are byte-identical and were found
            // only by counting the matches rather than by reading the diff.
            context.take_provenance_flatten();
            let text = localize_if_number(&value)?;
            // Same shape as the Variable arm — see `filter_output_is_safe`.
            // Seeded, not OR-ed — see the Variable arm (#2274).
            let is_safe = runtime_safe || value.string_conversion_is_safe();
            let text = if is_safe || !context.autoescape() {
                text
            } else {
                filters::html_escape(&text)
            };
            Ok(if capture.is_some() {
                let blank = blank_value.and_then(|(value, _)| {
                    let literal = value.to_string();
                    let escaped = if is_safe || !context.autoescape() {
                        literal.clone()
                    } else {
                        filters::html_escape(&literal)
                    };
                    if escaped != literal && escaping_erases_hiding_context(&literal) {
                        literal_blocked = true;
                        None
                    } else {
                        Some(escaped)
                    }
                });
                let literal = literal_value.and_then(|(value, _)| {
                    let literal = value.to_string();
                    let escaped = if is_safe || !context.autoescape() {
                        literal.clone()
                    } else {
                        filters::html_escape(&literal)
                    };
                    if escaped != literal && escaping_erases_hiding_context(&literal) {
                        literal_blocked = true;
                        None
                    } else {
                        Some(escaped)
                    }
                });
                R::captured_projection(
                    text,
                    LiteralOutput {
                        html: if literal_blocked {
                            Some(String::new())
                        } else {
                            literal
                        },
                        blank_html: if literal_blocked {
                            Some(String::new())
                        } else {
                            blank
                        },
                        blank_openings: Vec::new(),
                        openings: Vec::new(),
                        blocked: literal_blocked,
                    },
                )
            } else if R::TRACKED
                && expression_is_literal(expr, context)
                && filters_are_literal(filters, context)
            {
                R::context_literal(text)
            } else {
                text.into()
            })
        }

        Node::If {
            condition,
            true_nodes,
            false_nodes,
            in_tag_context,
            marker_id,
        } => render_if_output(
            condition,
            true_nodes,
            false_nodes,
            *in_tag_context,
            marker_id.as_deref(),
            context,
            |nodes, _branch, context| render_nodes_output::<L, R>(nodes, context, loader),
        ),

        Node::For {
            var_names,
            iterable,
            reversed,
            nodes,
            empty_nodes,
        } => {
            // Through `get_value` — the one filter-aware expression resolver
            // — so `{% for x in p|slice:":2" %}` applies the filter chain
            // instead of looking up a variable literally NAMED `p|slice:":2"`,
            // missing, and rendering an empty loop (#2325). Django resolves
            // this operand with a `FilterExpression`, the same object `{{ }}`
            // uses, and the silent-empty-region failure that drift produced is
            // the worst shape a template engine has.
            //
            // `get_value` keeps the `Context::resolve` getattr walk that this
            // arm previously called directly (#806, `{% for x in user.orders %}`
            // over a DB relation) — it is the last arm of `get_value_safe`.
            //
            // The runtime-safe flag `get_value_safe` also reports is
            // deliberately DISCARDED: honouring it would emit loop items
            // unescaped, which is the one direction this fix must not move
            // (`{% for x in p|safe %}` over-escapes, as it did before).
            let iterable_value = get_value_ignoring_failures(iterable, context)?;
            context.take_provenance_flatten();

            // Python iterates a string by CHARACTER, and #2325's own repro
            // table needs it: `{% for x in p|upper %}` over `"ab"` is `AB` in
            // Django, and `upper`/`join`/`first`/`last` all hand this arm a
            // string. Without it the filter now resolves correctly and the
            // loop STILL renders nothing, which is the same silent-empty
            // symptom one step further along. Normalised here rather than as a
            // fourth match arm so the string shares the whole loop body —
            // `{% empty %}`, `reversed`, `{% cycle %}`, nested loops — instead
            // of growing a parallel copy of it (#1646).
            //
            // A dict iterates its KEYS, by the same argument (#2334): a
            // `Value::Object` otherwise fell to the `_ =>` arm below and
            // rendered the `{% empty %}` block, so `{% for k in d %}` — and,
            // once `d.items` resolves, everything reached through it — was the
            // same silent-empty region. `{{ d|length }}`, `{{ d|join }}` and
            // `{% if k in d %}` have all agreed with Django on a dict all
            // along; `{% for %}` was the one iteration sink that did not.
            //
            // `normalised` records that the sequence being iterated is NOT the
            // resolved value's own indexable elements. See the safe-key
            // mapping below, which must not be registered in that case.
            //
            // `derived_grants` is the per-ITEM safety a normalised sequence
            // carries (#2361). The positional loop mapping below is refused
            // for exactly these shapes, so without it a `mark_safe` value
            // reached through `d.values` / `d.items` had no channel at all and
            // came out escaped. It is derived from the operand's own
            // PROVENANCE — the dict key each item came from — never from its
            // position, which is what keeps the #2334 hostile-key collision
            // closed. Empty for a non-normalised operand, where the loop
            // mapping is the (legitimate) channel.
            let (iterable_value, normalised, derived_grants) = match iterable_value {
                Value::String(s) | Value::SafeString(s) | Value::ModelName(s, _) => (
                    Value::List(s.chars().map(|c| Value::String(c.to_string())).collect()),
                    true,
                    Vec::new(),
                ),
                // A serialized Django model is not iterable (`list(model)` raises): it falls
                // through to the refusal arm below, as a live model handle does, rather than
                // iterating the keys of the map it was serialized to.
                model @ Value::Object(_) if model.model_str().is_some() => {
                    (model, false, Vec::new())
                }
                Value::Object(map) => (
                    // Each key as the VALUE it is, not its text: an int key
                    // binds `Value::Integer` so `{{ k }}` renders `0` and
                    // `{% if k == 0 %}` is true (#2339).
                    Value::List(djust_core::object_key::dict_iteration_values(&map)),
                    true,
                    // A KEY carries no mark — only the value beside it can —
                    // so a bare dict loop grants nothing. Left empty rather
                    // than filled with `false`s: absent and all-false are the
                    // same answer, and `item_grant` reads a short vec as
                    // "no grant".
                    Vec::new(),
                ),
                // A dict VIEW iterates its own items (#2340). `normalised`
                // stays true for the same reason a dict's does: the loop is
                // iterating something built from the resolved value, not that
                // value's own indexable elements — which is exactly what the
                // safe-key mapping below must not assume.
                Value::DictView { kind, items } => {
                    let grants = dict_view_item_grants(iterable, kind, &items, context);
                    (Value::List(items), true, grants)
                }
                // A container with no `Value` variant — `set()`, `{'a'}`, a
                // `dict_keys`, a class whose `__len__` is 0, a falsy
                // `__iter__` class (#2466, #2477/#2489). This arm is Django's
                // `ForNode` transcribed:
                //
                // ```python
                // if not hasattr(values, "__len__"):
                //     values = list(values)
                // if len(values) < 1:
                //     -> the {% empty %} block
                // ```
                //
                // — so `len(o) == 0` renders `{% empty %}` WITHOUT asking
                // whether the object is iterable at all (a class with only a
                // zero `__len__` renders empty on Django too), and anything
                // else iterates the ITEMS the conversion enumerated.
                //
                // An `Encoded` with neither falls through to `other` and
                // reaches the refusal arm below, which is right for every
                // member that reaches it: a `datetime`, a `complex(0)`, a
                // `__bool__`-False class with no `__len__` — `list(o)` raises
                // for all of them. The message names `e.type_name`, so it is
                // CPython's own.
                //
                // The set of shapes normalised here is a SUPERSET of the set
                // `filters::iter_values` answers `Some` for, by exactly the
                // zero-`__len__`-and-not-iterable shape — the two questions
                // Django asks in two places (#2466). Pinned, with that one
                // exemption named, by `for_iterability_agrees_with_iter_values`.
                Value::Encoded(ref e) if e.len == Some(0) => {
                    (Value::List(Vec::new()), true, Vec::new())
                }
                Value::Encoded(ref e) if e.items.is_some() => {
                    // No safety grant on any item, exactly as the `Object`
                    // arm above: these came from an arbitrary Python object
                    // through `extract::<Value>()` and carry no mark, so
                    // over-escaping is the direction to fail in.
                    let items = e.items.clone().unwrap_or_default();
                    (Value::List(items), true, Vec::new())
                }
                // A ONE-SHOT iterator — a generator, `iter(list)`,
                // `MultiValueDict.lists()` — carried with a live handle and
                // no items (#2613). THIS is the sink that consumes it, once:
                // Django's `list(values)` in `ForNode.render` (ADR-027 row V).
                // Same no-grant policy as the arm above.
                Value::Encoded(ref e) if e.iterable && e.items.is_none() && e.live.is_some() => {
                    let items = match e.consume_live_items() {
                        Some(Ok(items)) => items,
                        Some(Err(err)) => return Err(DjangoRustError::PythonException(err)),
                        None => Vec::new(),
                    };
                    (Value::List(items), true, Vec::new())
                }
                other => (other, false, Vec::new()),
            };

            match iterable_value {
                Value::List(items) | Value::Tuple(items) | Value::NamedTuple { items, .. } => {
                    // If list is empty, render the {% empty %} block
                    if items.is_empty() {
                        return render_nodes_output::<L, R>(empty_nodes, context, loader);
                    }

                    let parent_context = context.clone();
                    context.with_scope(|ctx| {
                        let context = &parent_context;
                        let mut output = R::default();
                        // ONE fresh `{% ifchanged %}` frame per EXECUTION of this
                        // loop, hoisted out of the iteration exactly as Django
                        // binds one `forloop` dict before iterating. Inside the
                        // iteration it would reset every item and the tag would
                        // report "changed" forever; outside the loop entirely, an
                        // inner loop re-entered by an outer one would wrongly keep
                        // the previous pass's comparison.
                        ctx.begin_loop_scope();

                        // The SUBTREE half of `Context::bind`, hoisted out of the
                        // iteration (#2361/#2363). Every iteration binds the same
                        // names, so the shadowed OUTER grants each would clear are
                        // the same ones — clearing them once is identical in
                        // effect and turns an O(N·len(safe_keys)) scan into one.
                        // The per-item `set_safety` below is the O(1) half.
                        //
                        // Without this, `{% for p in hostile %}{{ p }}{% endfor %}`
                        // with `p` marked in the context emitted the hostile items
                        // RAW: the loop bound the value and inherited the stale
                        // by-name grant.
                        for var_name in var_names {
                            ctx.revoke_safe_subtree(var_name);
                        }

                        // `forloop` is about to become this loop's own dict, so
                        // whatever a context variable of that name was granted
                        // goes with it — the same argument, and the same call,
                        // that binding a loop variable makes one line up (#2402).
                        // `{% for a in p %}{{ forloop }}{% endfor %}` over a
                        // context carrying a marked `forloop` would otherwise
                        // answer `is_safe("forloop")` from the shadowed grant and
                        // emit this dict unescaped; the dict is engine-built, but
                        // the ALIAS half of the revoke is what additionally keeps
                        // `{% with q=forloop %}` from resolving through a stale
                        // `forloop -> <marked path>`. Over-escaping is the
                        // direction to fail in.
                        ctx.revoke_safe_subtree("forloop");

                        // Create an iterator with indices, reversing if needed
                        let items_vec = items;
                        let indices_and_items: Vec<(usize, Value)> = if *reversed {
                            items_vec.into_iter().enumerate().rev().collect()
                        } else {
                            items_vec.into_iter().enumerate().collect()
                        };

                        // Django's `forloop` (#2402). `ForNode.render` opens with
                        //
                        //     if "forloop" in context: parentloop = context["forloop"]
                        //     else: parentloop = {}
                        //
                        // and then, once the sequence is known non-empty, writes
                        // `context["forloop"] = {"parentloop": parentloop}` and
                        // updates six counters per iteration. Every one of those
                        // seven names was UNBOUND here, so `{{ forloop.counter }}`
                        // missed and rendered `string_if_invalid` — a numbered
                        // list with no numbers, `{% if forloop.first %}` never
                        // true, `{% if not forloop.last %},{% endif %}` a comma
                        // after every element. Silent under-render, the shape this
                        // area keeps producing (#2325, #2334, #2377).
                        //
                        // Read out of `context`, not `ctx`: Django captures the
                        // parent BEFORE `context.push()`, and for a nested loop
                        // that parent is the enclosing loop's own dict (the outer
                        // `Node::For` rendered this body against its `ctx`).
                        // Absent at the outermost level, where Django's
                        // `parentloop` is an empty dict — NOT missing, so
                        // `{{ forloop.parentloop }}` renders `{}` and
                        // `{{ forloop.parentloop.counter }}` renders nothing.
                        let parentloop = match context.get("forloop") {
                            Some(value) => value.clone(),
                            None => Value::Object(Default::default()),
                        };
                        // Built once and mutated in place per iteration.
                        // `IndexMap::insert` on a present key keeps its POSITION,
                        // so the insertion order below is the render order of
                        // `{{ forloop }}` itself — which Django spells
                        // `{'parentloop': …, 'counter0': …, 'counter': …,
                        // 'revcounter': …, 'revcounter0': …, 'first': …,
                        // 'last': …}` and is a comparable output, not an internal
                        // detail.
                        let len_values = indices_and_items.len() as i64;
                        let mut loop_dict: indexmap::IndexMap<djust_core::ObjectKey, Value> =
                            indexmap::IndexMap::with_capacity(7);
                        loop_dict.insert("parentloop".into(), parentloop);
                        // Django 6.0+ adds `length` after `parentloop`, before
                        // the counters. Insertion order is observable when the
                        // whole forloop dict is rendered.
                        if django_6_or_later() {
                            loop_dict.insert("length".into(), Value::Integer(len_values));
                        }

                        // Save outer dj-if loop path for nested-loop composition
                        // and per-iteration uniqueness of `{% if %}` marker ids
                        // (#1832). The parent path (empty outside any loop) is
                        // read once; each iteration appends `-<index>` so a
                        // `{% if %}` rendered inside this loop gets a UNIQUE id
                        // per iteration that is also STABLE across re-renders
                        // that don't change loop structure. Uses the ORIGINAL
                        // item index (not the enumerate counter) so ids stay
                        // stable under `{% for ... reversed %}`. Mirrors the
                        // cycle-counter save/restore pattern above/below.
                        //
                        // A `Context` field, not a context key (#2529) — see
                        // `Context::set_dj_if_loop_path`.
                        let parent_if_loop_path = ctx.dj_if_loop_path().to_string();

                        // Per-item render cache (#1967). Enabled only when:
                        //   (a) a `LoopRenderCache` is installed for this render
                        //       (via `LoopCacheGuard`) AND it is enabled (the
                        //       Python `loop_render_cache_enabled` flag), and
                        //   (b) the loop body is CACHEABLE — i.e. it is NOT
                        //       position-dependent (no `{% if %}` / `{% cycle %}` /
                        //       nested loop / forloop reference / opaque Python tag)
                        //       AND it reads NOTHING but the loop variable(s). A body
                        //       that reads any OUTER-context var (`{{ prefix }}`,
                        //       `{% with l=flag %}`, `{% firstof flag x %}`) is NOT
                        //       cacheable: outer context is constant within a render
                        //       but not across renders, and the cache is persistent
                        //       across renders, so a reorder after an outer-var
                        //       change would serve stale fragments (#1967 review 🔴).
                        //       See `loop_cache::body_is_cacheable`.
                        // When disabled, `loop_caching_enabled` is `false` and the
                        // render path below is byte-identical to before #1967.
                        //
                        // Off, too, for a loop nested in an item the per-item
                        // store will keep (#4325 WP4): its placeholders would be
                        // stored with that item and served with no manifest
                        // entry behind them.
                        // Output served from either loop cache is not rendered,
                        // so it records no dj-model binding: neither cache is
                        // used for a body that may emit one while a recording
                        // runs.
                        let records_bindings = crate::model_bindings::is_recording()
                            && crate::model_bindings::nodes_may_emit_binding(nodes);
                        let loop_caching_enabled = !R::TRACKED
                            && !records_bindings
                            && !crate::loop_cache::with_active_item_store(|store| {
                                store.is_storing()
                            })
                            .unwrap_or(false)
                            && crate::loop_cache::with_active_cache(|cache| {
                                cache.body_cacheable(nodes, var_names)
                            })
                            .unwrap_or(false);

                        let loop_env = if loop_caching_enabled {
                            loop_environment(context)
                        } else {
                            String::new()
                        };

                        // The index-keyed per-item store (#4325): serves an
                        // item's output from the previous render when the item
                        // at that index hashes the same and nothing else its
                        // output reads changed (see `loop_cache::LoopItemStore`).
                        // Outermost loops only, an untracked render, a body the
                        // content cache did not take, an iterable with no safety
                        // mark under it and no Python object under a loop name.
                        let item_slot: Option<u64> = if loop_caching_enabled
                            || records_bindings
                            || R::TRACKED
                            || normalised
                            || context.get("forloop").is_some()
                        {
                            None
                        } else {
                            crate::loop_cache::with_active_item_store(|store| {
                                if !iterable.contains('|')
                                    && (context.has_safety_marks_under(iterable)
                                        || context
                                            .has_safety_marks_under(&context.alias_path(iterable)))
                                {
                                    return None;
                                }
                                if context.raw_py_objects().is_some_and(|objects| {
                                    objects.contains_key("forloop")
                                        || var_names.iter().any(|v| objects.contains_key(v))
                                        || crate::loop_cache::nested_loop_var_names(nodes)
                                            .iter()
                                            .any(|v| objects.contains_key(v))
                                }) {
                                    return None;
                                }
                                let env = loop_environment(ctx);
                                let site = format!(
                                    "{iterable}\u{1f}{reversed}\u{1f}{parent_if_loop_path}\u{1f}{}\u{1f}{}",
                                    ctx.dj_if_id_namespace(),
                                    ctx.dj_if_include_path(),
                                );
                                store.begin_loop(nodes, var_names, &site, &env, len_values as usize)
                            })
                            .flatten()
                        };

                        // No per-iteration `{% cycle %}` counter here any more (#2556):
                        // cycle state is per NODE per RENDER on the `Context`'s
                        // shared store, which the `ctx` clone above already
                        // shares, so a cycle inside the body advances on every
                        // render of the node — Django's model — and a
                        // `{% resetcycle %}` in the body can reach it.
                        for (counter, (index, item)) in indices_and_items.into_iter().enumerate() {
                            // #4325: the stored output of this index, when the
                            // item hashes as it did. Not plain data: rendered
                            // as usual, and the slot is emptied.
                            let mut item_hash: Option<u128> = None;
                            if let Some(key) = item_slot {
                                // A hit appends the stored HTML straight from
                                // the store, with no copy of it (#4325 C2).
                                let found = crate::loop_cache::with_active_item_store(|store| {
                                    match store.item_hash(&item) {
                                        Some(hash) => Some((
                                            hash,
                                            store.lookup_with(key, index, hash, |html| {
                                                output.push_str(html)
                                            }),
                                        )),
                                        None => {
                                            store.forget(key, index);
                                            None
                                        }
                                    }
                                })
                                .flatten();
                                match found {
                                    Some((_, true)) => continue,
                                    Some((hash, false)) => item_hash = Some(hash),
                                    None => {}
                                }
                            }
                            // Set the per-iteration dj-if loop path (#1832).
                            // Composes for nested loops: an inner For reads this
                            // (non-empty) path and appends its own `-<index>`,
                            // yielding e.g. `-3-2`.
                            ctx.set_dj_if_loop_path(format!("{parent_if_loop_path}-{index}"));

                            // The six per-iteration counters, in Django's own
                            // arithmetic (#2402). `counter` is the ITERATION
                            // ordinal, not the item's original index: Django
                            // reverses `values` and THEN enumerates, so under
                            // `{% for x in p reversed %}` the first item rendered
                            // is `counter == 1` / `first == True` while its
                            // `index` — which `__djust_if_loop_path` uses, and
                            // deliberately — is the LAST one. Using `index` here
                            // would agree on every forward loop and silently
                            // reverse the numbering on a reversed one.
                            loop_dict.insert("counter0".into(), Value::Integer(counter as i64));
                            loop_dict.insert("counter".into(), Value::Integer(counter as i64 + 1));
                            loop_dict.insert(
                                "revcounter".into(),
                                Value::Integer(len_values - counter as i64),
                            );
                            loop_dict.insert(
                                "revcounter0".into(),
                                Value::Integer(len_values - counter as i64 - 1),
                            );
                            loop_dict.insert("first".into(), Value::Bool(counter == 0));
                            loop_dict.insert(
                                "last".into(),
                                Value::Bool(counter as i64 == len_values - 1),
                            );
                            // BEFORE the loop-variable binding below, so a loop
                            // whose variable is literally named `forloop`
                            // (`{% for forloop in p %}`) binds the ITEM and wins —
                            // which is Django's order: `loop_dict` is written at
                            // the top of the iteration and `context[loopvar]` at
                            // the bottom.
                            ctx.set("forloop".to_string(), Value::Object(Box::new(loop_dict.clone())));

                            // The grant this item carries (#2361). Non-empty only
                            // for a NORMALISED operand, where the positional
                            // mapping below is refused and this by-key lookup is
                            // the only channel. The two are mutually exclusive by
                            // construction — `derived_grants` is populated only
                            // when `normalised`, the mapping registered only when
                            // `!normalised` — so they can never disagree about one
                            // item, which is what keeps this from being two
                            // mechanisms shadowing each other.
                            let grant = derived_grants.get(index).copied().unwrap_or_default();

                            // Handle tuple unpacking: {% for a, b in items %}
                            if var_names.len() == 1 {
                                // Single variable: {% for item in items %}
                                ctx.set(var_names[0].clone(), item);
                                // The O(1) half of `Context::bind` (the subtree
                                // half is hoisted above the loop). `false` REVOKES,
                                // so an unmarked item after a marked one is
                                // escaped rather than inheriting its neighbour's
                                // grant.
                                ctx.set_safety(&var_names[0], grant.whole);
                                // Track loop mapping for safe key resolution —
                                // but ONLY for a bare variable path. The mapping
                                // asserts `item` IS `<iterable>.<index>`, which
                                // `Context::is_safe` then looks up in `safe_keys`;
                                // once a filter is in play that correspondence is
                                // false (`slice` shifts indices, `dictsort`
                                // reorders), so establishing it could resolve a
                                // safety mark belonging to a DIFFERENT element
                                // (#2325). Registering nothing costs only
                                // over-escaping, which is the direction to fail in.
                                //
                                // `!normalised` is the same argument for the same
                                // reason, and for a dict it is a LIVE XSS rather
                                // than a theoretical one (#2334). `_collect_safe_keys`
                                // writes a dict's paths BY KEY NAME (`d.<key>`),
                                // while this mapping asserts `k` is `d.<index>`.
                                // Give a dict a key spelled `"1"` whose value is
                                // `mark_safe(...)` and `safe_keys` holds `d.1`; the
                                // loop's SECOND key — an entirely different string,
                                // and attacker-controlled if keys are user data —
                                // then resolves that mark and is emitted UNESCAPED.
                                // A string operand cannot collide the same way
                                // (`_collect_safe_keys` never descends into a str)
                                // but the correspondence is just as false, so both
                                // normalised shapes are excluded by one condition.
                                if !normalised && !iterable.contains('|') {
                                    ctx.set_loop_mapping(
                                        var_names[0].clone(),
                                        iterable.clone(),
                                        index,
                                    );
                                }
                            } else {
                                // Multiple variables: {% for key, value in items %}
                                //
                                // Django's `ForNode.render` checks ARITY before it
                                // unpacks anything, and RAISES on a mismatch:
                                //
                                //     try:               len_item = len(item)
                                //     except TypeError:  len_item = 1
                                //     if num_loopvars != len_item:
                                //         raise ValueError("Need %d values to unpack
                                //             in for loop; got %d. " % (...))
                                //     unpacked_vars = dict(zip(self.loopvars, item))
                                //
                                // djust padded the extra names with `Value::Missing`
                                // and rendered — so `{% for a, b in p %}` over
                                // `"abc"` rendered three iterations of `[a=][b=]`
                                // where Django refuses the template outright (#2387).
                                // That is MORE permissive than Django, and silently:
                                // the region rendered, with the variables empty.
                                let len_item = filters::python_len(&item).unwrap_or(1);
                                if len_item != var_names.len() {
                                    // Preserve Django's exception class as well
                                    // as its message at the Python boundary.
                                    return Err(DjangoRustError::PythonException(
                                        pyo3::exceptions::PyValueError::new_err(format!(
                                            "Need {} values to unpack in for loop; got {}. ",
                                            var_names.len(),
                                            len_item
                                        )),
                                    ));
                                }
                                match &item {
                                    Value::List(tuple_items)
                                    | Value::Tuple(tuple_items)
                                    | Value::NamedTuple {
                                        items: tuple_items, ..
                                    } => {
                                        // `zip(self.loopvars, item)`, and the arity
                                        // check above is what makes it total: the
                                        // two lengths are now equal by construction,
                                        // so there is no short-item branch to pad.
                                        for (i, (var_name, part)) in
                                            var_names.iter().zip(tuple_items.iter()).enumerate()
                                        {
                                            // The grant for THIS component
                                            // (#2361). Two provenances, and the
                                            // same mutual exclusion as the
                                            // single-variable branch:
                                            //
                                            // * NORMALISED — a `d.items` pair,
                                            //   whose second half is the dict
                                            //   VALUE. `derived_grants` looked
                                            //   it up by key name.
                                            // * NOT normalised — a genuine
                                            //   sequence of tuples, where
                                            //   `_collect_safe_keys` wrote the
                                            //   component's own positional path
                                            //   `<expr>.<index>.<i>`. The
                                            //   correspondence is real here
                                            //   (both sides positional), which
                                            //   is exactly what it is not for a
                                            //   dict, so no #2334 collision:
                                            //   this is the tuple-unpacking
                                            //   twin of the loop mapping the
                                            //   single-variable branch
                                            //   registers.
                                            //
                                            // A filtered operand gets nothing,
                                            // for the reason the loop mapping
                                            // is refused one (`slice` shifts
                                            // indices, `dictsort` reorders).
                                            let part_safe = if normalised {
                                                i == 1 && grant.second
                                            } else if iterable.contains('|') {
                                                false
                                            } else {
                                                matches!(part, Value::String(_))
                                                    && context
                                                        .is_safe(&format!("{iterable}.{index}.{i}"))
                                            };
                                            ctx.set(var_name.clone(), part.clone());
                                            ctx.set_safety(var_name, part_safe);
                                            // The alias for the paths BENEATH
                                            // this component (#2375).
                                            // `set_safety` above grants the
                                            // component ITSELF; `{{ b.z }}`
                                            // needs `b.z -> <expr>.<index>.<i>.z`,
                                            // which only an alias can express.
                                            //
                                            // Registered under EXACTLY the
                                            // condition `part_safe`'s own
                                            // positional lookup uses, and for
                                            // exactly the same reason: the
                                            // correspondence is real only when
                                            // both sides are positional. A
                                            // NORMALISED source (a dict view)
                                            // is refused because
                                            // `_collect_safe_keys` spells a
                                            // dict BY KEY NAME and this
                                            // asserts an INDEX — the #2334
                                            // collision, which is a live XSS
                                            // for attacker-controlled keys —
                                            // and a FILTERED one because
                                            // `slice` shifts and `dictsort`
                                            // reorders.
                                            if !normalised && !iterable.contains('|') {
                                                // Against `ctx`: the loop body
                                                // renders there, so an outer
                                                // loop's alias on the iterable
                                                // name is the one that applies
                                                // — the same context
                                                // `set_loop_mapping` uses one
                                                // branch over.
                                                let base = ctx.alias_path(iterable);
                                                ctx.set_alias(
                                                    var_name.clone(),
                                                    format!("{base}.{index}.{i}"),
                                                );
                                            }
                                        }
                                    }
                                    other => {
                                        // Not a sequence, but its `len()` matched —
                                        // so Django unpacks it too, because `zip`
                                        // ITERATES the item rather than indexing it.
                                        // `{% for a, b in p %}` over `[{"x": 1,
                                        // "y": 2}]` binds `a="x"`, `b="y"` (a dict
                                        // iterates its keys) and over `["ab"]` binds
                                        // `a="a"`, `b="b"`. djust bound the whole
                                        // item to the first name and `Missing` to
                                        // the rest, so the dict case rendered its
                                        // own repr into `{{ a }}`.
                                        //
                                        // Total by construction: every variant
                                        // `python_len` answers `Some` for is one
                                        // `iter_values` answers `Some` for, with the
                                        // same count — the pair is pinned by
                                        // `python_len_agrees_with_iter_values`.
                                        //
                                        // One shape is exempt there and cannot
                                        // reach here (#2466): a Python class with
                                        // only `__len__` has a length and is not
                                        // iterable, but `falsy_opaque` only ever
                                        // builds it with length 0, and the arity
                                        // check above refuses any item whose length
                                        // is not `var_names.len()` — which is never
                                        // 0. So the `unwrap_or_default()` below
                                        // still cannot silently pad.
                                        //
                                        // NO safety grant on any component, and that
                                        // is deliberate rather than an omission.
                                        // `_collect_safe_keys` spells a dict BY KEY
                                        // NAME, so the positional `<expr>.<index>.<i>`
                                        // lookup the sequence arm uses would be the
                                        // #2334 collision — live XSS for
                                        // attacker-controlled keys — and it never
                                        // descends into a `str` at all. Over-escaping
                                        // is the direction to fail in.
                                        let parts =
                                            filters::iter_values(other)?.unwrap_or_default();
                                        for (var_name, part) in var_names.iter().zip(parts) {
                                            ctx.set(var_name.clone(), part);
                                            ctx.set_safety(var_name, false);
                                        }
                                    }
                                }
                            }
                            if loop_caching_enabled {
                                // Build a content hash from the loop-variable
                                // bindings the body reads (the item value). The
                                // body is position-INDEPENDENT (checked above), so
                                // its output is fully determined by these bindings
                                // plus the constant-across-iterations outer context.
                                let bindings: Vec<(&str, &Value)> = var_names
                                    .iter()
                                    .filter_map(|name| ctx.get(name).map(|v| (name.as_str(), v)))
                                    .collect();
                                // Fold the For-node body identity into the key so
                                // sibling loops sharing a loop-var name over
                                // equal-content items can't cross-render (#2067).
                                let hash = crate::loop_cache::content_hash(
                                    (nodes.as_ptr() as usize, nodes.len()),
                                    &loop_env,
                                    &bindings,
                                );

                                // Cache HIT → reuse the previously rendered
                                // fragment (a reorder is all hits). MISS → render
                                // via the AST and insert.
                                let cached =
                                    crate::loop_cache::with_active_cache(|cache| cache.get(hash))
                                        .flatten();
                                // The item's full rendered HTML (from the render
                                // cache on a hit, freshly rendered on a miss). This
                                // is what the PARSE cache (#1970) records in its
                                // per-render manifest as `item_html` — used by
                                // `render_with_diff` both to populate the parse cache
                                // (on a parse-miss) and to reconstruct the full HTML
                                // for the fallback / `last_html`.
                                let item_html = match cached {
                                    Some(html) => R::from(html),
                                    None => {
                                        // A read through a live object is not in `hash`
                                        // (train/2.0-ah review B2/B3): the render
                                        // sidecar walk (a row's relation, #4069) and a
                                        // handle on an opaque carrier (a #3936 state
                                        // model handle, a row a relation walk returned)
                                        // hash as `str(o)` at most. Every resolve of
                                        // such a binding goes through
                                        // `Context::walk_from_handle`, which counts it,
                                        // a custom filter's operand included. That item
                                        // is emitted as rendered and stored in neither
                                        // cache; a temporal handle is not counted.
                                        let live_before = djust_core::context::live_read_count();
                                        let html = render_nodes_output::<L, R>(nodes, ctx, loader)?;
                                        if djust_core::context::live_read_count() != live_before {
                                            output.append(&html);
                                            continue;
                                        }
                                        crate::loop_cache::with_active_cache(|cache| {
                                            cache.insert(hash, html.to_string())
                                        });
                                        html
                                    }
                                };

                                // Parse cache (#1970): a SECOND cache keyed by the
                                // SAME content hash, holding the item's PARSED VNode
                                // subtree so a reorder skips html5ever-parse too. We
                                // gate on the item's rendered root tag being
                                // foster-parenting-SAFE (not a `<tr>`/`<option>`/…),
                                // because the placeholder we emit (`<dj-pc>`) would
                                // be relocated/dropped by html5ever inside a
                                // table/select container, corrupting structure. When
                                // eligible AND the parse cache already holds this
                                // item's subtree, emit a tiny `<dj-pc h=..>`
                                // PLACEHOLDER instead of the full item HTML — the
                                // assembled string `output` becomes a REDUCED HTML
                                // that html5ever parses cheaply; `render_with_diff`
                                // then splices the cached subtree back in. Otherwise
                                // emit the real item HTML (a parse MISS that
                                // `render_with_diff` parses + caches). Either way the
                                // manifest records the item so `render_with_diff` can
                                // reconstruct the full HTML and validate the splice.
                                // Foster-safe AND block-level first root (#2999).
                                let foster_safe =
                                    crate::loop_cache::item_html_is_parse_cache_eligible(
                                        &item_html,
                                    );
                                let parse_hit = foster_safe
                                    && crate::loop_cache::with_active_cache(|cache| {
                                        cache.has_parsed(hash)
                                    })
                                    .unwrap_or(false);
                                let mut recorded = false;
                                if foster_safe {
                                    recorded = crate::loop_cache::with_active_cache(|cache| {
                                        cache.record_manifest_item(
                                            hash,
                                            parse_hit,
                                            item_html.to_string(),
                                        );
                                    })
                                    .is_some();
                                }
                                if recorded && parse_hit {
                                    // Parse-cache HIT: emit the lightweight
                                    // placeholder tagged with THIS render's nonce
                                    // (`<dj-pc-<nonce> h=..>`) so it is unforgeable
                                    // by `|safe` item content; the full item HTML
                                    // lives in the manifest for reconstruction.
                                    let nonce =
                                        crate::loop_cache::with_active_cache(|cache| cache.nonce())
                                            .unwrap_or(0);
                                    output.push_str(&crate::loop_cache::render_loop_placeholder(
                                        hash, nonce,
                                    ));
                                } else {
                                    // Parse-cache MISS (or non-eligible item): emit
                                    // the real item HTML. `render_with_diff` parses
                                    // it and (for recorded eligible items) caches the
                                    // resulting subtree.
                                    output.append(&item_html);
                                }
                            } else if let (Some(key), Some(hash)) = (item_slot, item_hash) {
                                // #4325: render, and store unless the render
                                // read anything live from Python.
                                // `storing` keeps a nested loop's placeholders
                                // out of the stored bytes (#4325 WP4); left
                                // again before an error propagates.
                                let live_before = djust_core::context::live_read_count();
                                crate::loop_cache::with_active_item_store(|store| {
                                    store.enter_storing()
                                });
                                let rendered = render_nodes_output::<L, R>(nodes, ctx, loader);
                                crate::loop_cache::with_active_item_store(|store| {
                                    store.leave_storing()
                                });
                                let html = rendered?;
                                let pure = djust_core::context::live_read_count() == live_before;
                                crate::loop_cache::with_active_item_store(|store| {
                                    if pure {
                                        store.store(key, index, hash, html.to_string());
                                    } else {
                                        store.forget(key, index);
                                    }
                                });
                                output.append(&html);
                            } else {
                                output.append(&render_nodes_output::<L, R>(nodes, ctx, loader)?);
                            }
                        }

                        // Restore the outer dj-if loop path (#1832): empty
                        // outside any loop, which Node::If appends as nothing.
                        ctx.set_dj_if_loop_path(parent_if_loop_path);

                        // Clear loop mappings after the loop
                        for var_name in var_names {
                            ctx.clear_loop_mapping(var_name);
                        }

                        Ok(output)
                    })
                }
                // Django REFUSES a non-iterable operand, and this arm used to
                // render the `{% empty %}` block for every one of them (#2382).
                //
                // `ForNode.render` is precise about which shapes reach which
                // answer:
                //
                //     values = self.sequence.resolve(context, ignore_failures=True)
                //     if values is None:
                //         values = []
                //     if not hasattr(values, "__len__"):
                //         values = list(values)          # <- TypeError here
                //     len_values = len(values)
                //     if len_values < 1:
                //         return self.nodelist_empty.render(context)
                //
                // So `None` — and an operand that does not resolve, which
                // `ignore_failures=True` turns into `None` — becomes `[]` and
                // takes the empty branch. Everything else without a `__len__`
                // goes through `list()`, which raises for a value that is not
                // iterable. A `bool`, an `int`, a `float` and a `Decimal` all
                // land there; the issue that surfaced this framed it as a bool
                // problem, and measuring the axis showed it is about
                // non-iterables and not about falsiness.
                //
                // Raising matches Django, and matches the posture three fixes
                // took in the same week: #2328 (an unparseable filter
                // argument), #2387 (`{% for %}`'s own unpack arity) and #2400
                // (a wrong argument count) all chose Django's refusal over
                // silent degradation, in development and in production alike.
                // What djust rendered instead was not "less" — it was the
                // WRONG branch, with no signal anywhere that the operand was a
                // scalar.
                Value::Missing | Value::None => {
                    // Django's `values is None` / `ignore_failures` arm. Not
                    // folded into the raise below: these two are the reason
                    // this class is about non-iterables rather than falsiness,
                    // and they AGREE today.
                    render_nodes_output::<L, R>(empty_nodes, context, loader)
                }
                other => Err(DjangoRustError::TemplateError(format!(
                    "'{}' object is not iterable",
                    python_type_name_for_iteration(&other)
                ))),
            }
        }

        Node::Block { name: _, nodes } => {
            render_block_output(nodes, context, |nodes, _branch, context| {
                render_nodes_output::<L, R>(nodes, context, loader)
            })
        }

        Node::Include {
            origin,
            template,
            with_vars,
            only,
            site_id,
        } => {
            // Load and render the included template
            if let Some(loader) = loader {
                // Django's `{% include %}` operand is a FilterExpression, so
                // an unquoted token is a context lookup, not a filename
                // (#2517): `{% include template_name %}` renders the template
                // NAMED BY `template_name`. Treating it literally is why that
                // form reported `Template not found: template_name` — the
                // variable's own spelling, which is the tell.
                //
                let literal = is_quoted_literal(template)
                    && !crate::filter_lexer::has_unquoted_pipe(template);
                let (mut value, _) = get_value_safe(template.trim(), context)?;
                context.take_provenance_flatten();
                if matches!(value, Value::Missing) {
                    value =
                        Value::String(context.string_if_invalid_for(template).unwrap_or_default());
                }
                let object = template_object(&value)?;
                let candidates: Vec<Value> = if object.is_some() || !value.is_truthy() {
                    Vec::new()
                } else if let Value::String(name)
                | Value::SafeString(name)
                | Value::ModelName(name, _) = &value
                {
                    if literal {
                        crate::inheritance::construct_relative_path_allow_recursion(
                            origin.as_deref(),
                            template,
                            true,
                        )?;
                    }
                    vec![Value::String(
                        crate::inheritance::construct_relative_path_allow_recursion(
                            origin.as_deref(),
                            name,
                            literal,
                        )?,
                    )]
                } else {
                    // Django consumes iterable candidates once. Unlike a
                    // string operand, their names are not made relative.
                    filters::iter_values(&value)?.ok_or_else(|| {
                        DjangoRustError::PythonException(pyo3::exceptions::PyTypeError::new_err(
                            format!(
                                "'{}' object is not iterable",
                                filters::python_type_name(&value)
                            ),
                        ))
                    })?
                };
                let empty_candidates = candidates.is_empty();
                let mut not_found = Vec::new();
                let mut selected = None;
                // Django 6 treats most non-string names as missing and tries later
                // candidates. If none succeed, join(not_found) raises for the
                // first non-string entry, with its index among unique names.
                let mut first_invalid: Option<(usize, String)> = None;
                for candidate in candidates {
                    // Validate each candidate only when it is reached; a later
                    // invalid name cannot invalidate an earlier successful one.
                    let name = match candidate {
                        Value::String(name)
                        | Value::SafeString(name)
                        | Value::ModelName(name, _) => name,
                        other => {
                            let kind = filters::python_type_name(&other).to_owned();
                            if kind == "bytes" {
                                let message = if django_6_or_later() {
                                    "a bytes-like object is required, not 'str'"
                                } else {
                                    "Can't mix strings and bytes in path components"
                                };
                                return Err(DjangoRustError::PythonException(
                                    pyo3::exceptions::PyTypeError::new_err(message),
                                ));
                            }
                            if django_6_or_later() {
                                if first_invalid.is_none() {
                                    first_invalid = Some((not_found.len(), kind));
                                }
                                continue;
                            }
                            return Err(DjangoRustError::PythonException(
                                pyo3::exceptions::PyTypeError::new_err(format!(
                                    "join() argument must be str, bytes, or os.PathLike object, not '{kind}'",
                                )),
                            ));
                        }
                    };
                    // Preserve cached node allocation identity for loop caches.
                    match loader.load_template_cached(&name) {
                        Ok(nodes) => {
                            selected = Some((name, nodes));
                            break;
                        }
                        Err(DjangoRustError::TemplateNotFound { name, .. })
                        | Err(DjangoRustError::TemplateSelectionNotFound { name }) => {
                            if !not_found.contains(&name) {
                                not_found.push(name);
                            }
                        }
                        Err(error) => return Err(error),
                    }
                }
                if selected.is_none() {
                    if let Some((index, kind)) = first_invalid {
                        return Err(DjangoRustError::PythonException(
                            pyo3::exceptions::PyTypeError::new_err(format!(
                                "sequence item {index}: expected str instance, {kind} found"
                            )),
                        ));
                    }
                }
                let (name, nodes) = if object.is_some() {
                    (String::new(), std::sync::Arc::from(Vec::<Node>::new()))
                } else {
                    selected.ok_or_else(|| DjangoRustError::TemplateSelectionNotFound {
                        name: if empty_candidates {
                            "No template names provided".to_string()
                        } else {
                            not_found.join(", ")
                        },
                    })?
                };
                let name = name.as_str();
                let live_dynamic = !literal && context.guard_dynamic_recursive_partials();
                let _dynamic_guard = DynamicIncludeGuard::enter(live_dynamic);

                // An included template may itself `{% extends %}` — Django
                // renders it as a template in its own right, so its inheritance
                // chain resolves before its body does. Rendering the raw nodes
                // instead reached the `Node::Extends` arm, whose whole job is to
                // say "this should have been handled at template level", so
                // `{% include %}` of an extending template RAISED (#2531).
                //
                // Resolved here rather than in the loader: the chain needs the
                // render context (a variable parent name) and the loader is
                // also the parse cache, which is shared across renders.
                // This include site's contribution to the dj-if marker-id
                // path (#2689), composed onto whatever chain reached here so
                // nested includes nest. `site_id` is LEXICAL (the including
                // template's source hash plus this tag's document-order
                // ordinal), so a conditional sibling include cannot renumber
                // it and the ids stay stable across renders — which is what
                // the client needs, since it keys DOM subtrees on them.
                let parent_include_path = context.dj_if_include_path().to_string();
                let child_include_path = match site_id {
                    Some(site) => format!("{parent_include_path}-i{site}"),
                    // Hand-built or reconstructed `Include` nodes never went
                    // through the parser's assignment pass; add no suffix,
                    // which is exactly the pre-#2689 behaviour.
                    None => parent_include_path.clone(),
                };

                // Create context for included template
                let mut fresh_context = if *only {
                    Some({
                        // Only use with_vars, not parent context. The render-time
                        // switches are not "context", they are the render's: the
                        // fresh Context must carry the parent's dj-if marker
                        // setting or a plain page with an `only` include leaks
                        // the markers again (#2519). (`auto_call` is not carried
                        // here either — pre-existing, tracked in the #2519
                        // follow-up issue.)
                        let mut fresh = Context::new();
                        fresh.inherit_lazy_unknown_effect(context);
                        fresh.set_emit_dj_if_markers(context.emit_dj_if_markers());
                        fresh.set_guard_dynamic_recursive_partials(
                            context.guard_dynamic_recursive_partials(),
                        );
                        // The included body renders INSIDE the enclosing
                        // iteration, so its `{% if %}` ids must carry the same
                        // per-iteration suffix (#1832, #2529).
                        fresh.set_dj_if_loop_path(context.dj_if_loop_path());
                        // Likewise the enclosing component instance: a marker
                        // inside a component's `{% include … only %}` still
                        // belongs to that component's namespace (#2686).
                        fresh.set_dj_if_id_namespace(context.dj_if_id_namespace());
                        // ...and the include-site path of the chain that
                        // reached here, extended by THIS site (#2689). Set on
                        // the fresh context for the same reason the two above
                        // are: `only` drops context, not render-time switches.
                        fresh.set_dj_if_include_path(child_include_path.clone());
                        // Django's `context.new()` is `copy(self)`, so the
                        // `{% autoescape %}` policy crosses an `only` include
                        // (#2556, `include14`).
                        fresh.set_autoescape(context.autoescape());
                        fresh.set_string_if_invalid(context.string_if_invalid());
                        // Neither `{% cycle %}` nor `{% ifchanged %}` state is
                        // carried across here, and NOT for the reason a first
                        // pass gave. Django's `context.new()` does keep the
                        // parent's `render_context` OBJECT — but `Template.render`
                        // then `push_state`s a fresh frame onto it for the
                        // included render, and `RenderContext` reads only that
                        // frame. So a `{% cycle %}` in an include (plain or
                        // `only`) starts fresh on every execution — measured:
                        // `{% for x in v %}{% include 'cyc.html' %}{% endfor %}`
                        // is `aaa` on Django 5.2 — and so does an
                        // `{% ifchanged %}` outside a loop. Both stores are
                        // keyed on the render frame `begin_template_render`
                        // mints below (`Context::cycle_key`, #2657), which is
                        // what makes the plain-include branch — a scope on the
                        // SAME context — isolate too. A comment here once said
                        // the opposite of a `{% cycle %}`, and it motivated an
                        // equally wrong `{% ifchanged %}` share in the #2650
                        // review rounds; the measurement is the rule.
                        fresh
                    })
                } else {
                    None
                };
                let mut bindings = Vec::new();
                let mut pending = Vec::new();
                for (key, expression) in with_vars {
                    let (value, safe) = get_value_safe(expression, context)?;
                    bindings.push((
                        key.clone(),
                        value,
                        safe,
                        R::TRACKED && expression_is_literal(expression, context),
                        captured_expression(expression, context),
                    ));
                    if let Some(path) = bare_dotted_path(expression) {
                        pending.push((key.clone(), context.alias_path(path)));
                    }
                }
                let bound: Vec<&str> = with_vars.iter().map(|(name, _)| name.as_str()).collect();
                let shared = loader.shares_include_nodes(name);
                let identity = context
                    .node_identity()
                    .unwrap_or((node as *const Node as usize, 0));
                let render_include = |include_context: &mut Context| {
                    include_context.enter_include_instance(shared, identity);
                    include_context.begin_template_render();
                    for (name, value, safe, literal, capture) in bindings {
                        include_context.bind(name.clone(), value, safe);
                        if literal {
                            include_context.mark_template_literal(&name);
                        }
                        if let Some(capture) = capture {
                            include_context.mark_captured_literals(&name, capture);
                        }
                    }
                    register_binding_aliases(include_context, pending, &bound);
                    if let Some(object) = &object {
                        if include_context.guard_dynamic_recursive_partials()
                            && DYNAMIC_INCLUDE_DEPTH.with(|depth| depth.get() > 0)
                            && !dynamic_template_object_is_safe(object)?
                        {
                            return Err(DjangoRustError::TemplateError(
                                "Dynamic template object cannot be verified free of recursive partials for LiveViews".to_string(),
                            ));
                        }
                        return render_template_object(object, include_context).map(R::from);
                    }
                    // Resolve the parent only after `with` and `only` establish
                    // the context in which the included template renders.
                    let resolved_nodes;
                    let nodes: std::sync::Arc<[Node]> =
                        if nodes.iter().any(|n| matches!(n, Node::Extends(_))) {
                            let chain = crate::inheritance::build_inheritance_chain_from(
                                nodes.to_vec(),
                                loader,
                                10,
                                Some(name),
                                Some(include_context),
                            )?;
                            let root = chain.get_root_nodes().to_vec();
                            resolved_nodes = chain.apply_block_overrides(&root);
                            std::sync::Arc::from(resolved_nodes.as_slice())
                        } else {
                            nodes
                        };

                    if include_context.guard_dynamic_recursive_partials()
                        && DYNAMIC_INCLUDE_DEPTH.with(|depth| depth.get() > 0)
                        && contains_recursive_partial(&nodes)
                    {
                        return Err(DjangoRustError::TemplateError(
                            "Recursive named partials selected by dynamic includes are unsupported for LiveViews".to_string(),
                        ));
                    }
                    // A template may include itself, as deep as its data goes.
                    let _recursion = RecursionGuard::enter()?;
                    let mut output = grow_stack(|| {
                        render_nodes_output::<L, R>(&nodes, include_context, Some(loader))
                    })?;
                    if R::TRACKED && output.has_origin() {
                        output.identify(&format!("include:{}", name));
                    }
                    Ok(output)
                };
                if let Some(fresh) = fresh_context.as_mut() {
                    render_include(fresh)
                } else {
                    // `with_scope` pushes a context FRAME; the marker-id path
                    // is a context FIELD, so restore it by hand on the way out
                    // exactly as the `{% for %}` arm does for the loop path.
                    context.set_dj_if_include_path(child_include_path);
                    let rendered = context.with_scope(render_include);
                    context.set_dj_if_include_path(parent_include_path);
                    rendered
                }
            } else {
                // No loader available — silently omit ({% include %} without a loader
                // is valid in tests where only a fragment is rendered)
                Ok((String::new()).into())
            }
        }

        Node::CsrfToken => {
            // Render CSRF token hidden input if a real token is available.
            // When no token is in context (e.g., LiveView re-render without
            // request context), render nothing so client.js falls through to
            // reading the CSRF cookie instead. Previously rendered a
            // "CSRF_TOKEN_NOT_PROVIDED" placeholder that poisoned client.js's
            // CSRF lookup, causing HTTP fallback 403 errors. (#696)
            let token = context
                .get("csrf_token")
                .map(|v| v.to_string())
                .filter(|t| !t.is_empty());

            match token {
                Some(t) => {
                    let escaped = filters::html_escape(&t);
                    Ok((format!(
                        "<input type=\"hidden\" name=\"csrfmiddlewaretoken\" value=\"{escaped}\">"
                    ))
                    .into())
                }
                None => Ok((String::new()).into()),
            }
        }

        Node::DjustAudio => {
            // Same markup and escaping as the Python `djust_audio` tag
            // (`format_html`, which escapes the manifest like `html_escape`).
            // Absent or `None` is an error, like the Python tag's `is None`.
            let manifest = context
                .get("djust_audio_manifest")
                .filter(|v| !matches!(v, Value::None | Value::Missing))
                .ok_or_else(|| {
                    DjangoRustError::TemplateError(
                        "djust_audio requires AudioMixin on the view".to_string(),
                    )
                })?;
            let escaped = filters::html_escape(&manifest.to_string());
            Ok((format!("{DJUST_AUDIO_OPEN}{escaped}{DJUST_AUDIO_CLOSE}")).into())
        }

        Node::Static(operand) => {
            // Render static file URL
            // Get STATIC_URL from context (should be provided by Django)
            let static_url = context
                .get("STATIC_URL")
                .map(|v| v.to_string())
                .unwrap_or_else(|| "/static/".to_string());

            // A quoted operand is the path itself; an unquoted one is a
            // variable / filter expression resolved from the context (#2660),
            // as Django's `StaticNode` does. A missing variable renders
            // Django's empty string, so `{% static p %}` with `p` unbound is
            // `/static/` on both engines.
            let path = if is_quoted_arg(operand) {
                operand[1..operand.len() - 1].to_string()
            } else {
                match get_value(operand, context)? {
                    Value::Missing | Value::None => String::new(),
                    v => v.to_string(),
                }
            };
            Ok((format!("{static_url}{path}")).into())
        }

        Node::With { assignments, nodes } => {
            render_with_output(assignments, nodes, context, |nodes, _branch, context| {
                render_nodes_output::<L, R>(nodes, context, loader)
            })
        }

        Node::Extends(_) => {
            // Extends should be handled at template level, not during node rendering
            // This is a marker node that triggers inheritance processing
            Err(DjangoRustError::TemplateError(
                "{% extends %} must be processed at template level, not during rendering"
                    .to_string(),
            ))
        }

        Node::Comment => Ok((String::new()).into()),
        Node::Load(_) => Ok((String::new()).into()), // No-op at render time; preserved for reconstruction

        Node::WidthRatio {
            value,
            max_value,
            max_width,
            asvar,
        } => {
            let result = width_ratio(value, max_value, max_width, context)?;
            // `as <var>` renders NOTHING (Django's `WidthRatioNode.render`).
            // The ASSIGNMENT half lives in `sibling_updates`, which only the
            // sibling-aware loops can apply — a lone node has no sibling to
            // hand a mutated context to, exactly as `Node::AssignTag` here
            // invokes its handler and discards the updates.
            Ok((if asvar.is_some() {
                String::new()
            } else {
                result
            })
            .into())
        }

        Node::FirstOf { args, asvar } => {
            // `as <var>` renders NOTHING; the assignment is `sibling_updates`'
            // job, exactly as for `Node::WidthRatio` above.
            if asvar.is_some() {
                return Ok((String::new()).into());
            }
            let (value, literal, capture) = first_of(args, context)?;
            let text = value.map(|v| v.to_string()).unwrap_or_default();
            Ok(if let Some(capture) = capture {
                R::captured_projection(text, capture)
            } else if literal {
                R::context_literal(text)
            } else {
                text.into()
            })
        }

        Node::TemplateTag(name) => {
            // {% templatetag openblock %} → {%
            let output = match name.as_str() {
                "openblock" => "{%",
                "closeblock" => "%}",
                "openvariable" => "{{",
                "closevariable" => "}}",
                "openbrace" => "{",
                "closebrace" => "}",
                "opencomment" => "{#",
                "closecomment" => "#}",
                _ => {
                    return Err(DjangoRustError::TemplateError(format!(
                        "Unknown templatetag argument: '{name}'"
                    )));
                }
            };
            Ok((output.to_string()).into())
        }

        Node::AutoEscape { on, nodes } => {
            // Escaping policy has lexical extent, but assignments in this
            // body belong to the surrounding variable scope.
            let previous = context.autoescape();
            context.set_autoescape(*on);
            let result = render_nodes_output::<L, R>(nodes, context, loader);
            context.set_autoescape(previous);
            result
        }

        Node::Spaceless { nodes } => {
            // {% spaceless %}...{% endspaceless %} → remove whitespace between HTML tags
            let content = render_nodes_output::<L, R>(nodes, context, loader)?;
            // Remove whitespace between > and <
            let text = SPACELESS_RE.replace_all(content.trim(), "><").to_string();
            if R::TRACKED {
                let output = content.into_authored_output();
                let mut literal = output.3;
                literal.blank_html = literal
                    .blank_html
                    .map(|literal| SPACELESS_RE.replace_all(literal.trim(), "><").to_string());
                literal.html = literal
                    .html
                    .map(|literal| SPACELESS_RE.replace_all(literal.trim(), "><").to_string());
                Ok(R::captured_projection(text, literal))
            } else {
                Ok(text.into())
            }
        }

        Node::Filter { filters, nodes } => {
            // {% filter f1|f2 %}…{% endfilter %} (#2556). Django's
            // `FilterNode.render`: `output = self.nodelist.render(context)`
            // — a `SafeString` — then `with context.push(var=output):
            // return self.filter_expr.resolve(context)` where
            // `filter_expr = compile_filter("var|" + rest)`.
            //
            // The body renders with `<!--dj-if-->` markers OFF: marker bytes
            // that go through `upper` or `cut` are not a VDOM boundary the
            // client could match, so a `{% if %}` inside a `{% filter %}`
            // block is text, not a keyed subtree (documented limitation).
            let previous_markers = context.emit_dj_if_markers();
            context.set_emit_dj_if_markers(false);
            // The filters rewrite the body (`force_escape` turns its markup
            // into text), so its dj-model bindings do not count.
            let body = {
                let _bindings = crate::model_bindings::Suppress::begin();
                render_nodes_output::<L, R>(nodes, context, loader)
            };
            context.set_emit_dj_if_markers(previous_markers);
            let body = body?;
            // `bind`, SAFE: `NodeList.render` returns `SafeString`, which is
            // what the chain's `needs_autoescape` / `is_safe` filters read as
            // their input term — `cycle21`'s `force_escape` re-escapes the
            // already-escaped body because that is what `force_escape` does
            // to any input, safe or not.
            let mut ctx = context.clone();
            ctx.push();
            ctx.bind("var".to_string(), Value::String(body.to_string()), true);
            // ONE pipe loop: `get_value_safe` is the resolver `{{ }}`,
            // `{% firstof %}` and `{% cycle %}` share, so every filter rule
            // is the one they have — never a second copy.
            //
            // And NO emit-time escape, measured against Django 5.2.16: a
            // `FilterNode`'s return is joined into the `NodeList` output
            // as-is — only `VariableNode` calls `render_value_in_context`.
            // `{% filter upper %}{{ p }}{% endfilter %}` is `&LT;SCRIPT&GT;`
            // on Django (the body's own escape, upper-cased), not the
            // `&amp;LT;` a second escape would make of it. The block's
            // output is therefore exactly the chain's output.
            if R::TRACKED {
                ctx.mark_captured_literals("var", body.into_authored_output().3);
            }
            let expr = format!("var|{}", format_filter_chain(filters));
            let (value, _runtime_safe) = get_value_safe(&expr, &ctx)?;
            let text = if matches!(value, Value::Missing) {
                String::new()
            } else {
                value.to_string()
            };
            let literals = ctx.take_provenance_flatten();
            if R::TRACKED {
                Ok(R::captured_projection(text, literal_run(literals)))
            } else {
                Ok(text.into())
            }
        }

        Node::Cycle {
            values,
            name: None,
            id,
            ..
        } => {
            // {% cycle v1 v2 … %} without a name (#2556): advance this node's
            // per-render iterator and emit. The `as name` form is a sibling
            // update (`sibling_updates`), which is where its single advance
            // and its binding live; this arm is only ever reached for a
            // cycle that binds nothing.
            let (value, runtime_safe, literal, capture) = cycle_step(values, id, context)?;
            let text = cycle_emit(&value, runtime_safe, context.autoescape());
            Ok(if let Some(capture) = capture {
                R::captured_projection(text, capture)
            } else if literal {
                R::context_literal(text)
            } else {
                text.into()
            })
        }

        Node::Cycle { name: Some(_), .. } => {
            // Unreachable through the sibling-aware loops (every loop asks
            // `sibling_updates` first); a direct caller gets the same bytes
            // as the loop would have emitted, with the same single advance.
            match sibling_updates(node, context, loader)? {
                Some(effect) => Ok(if let Some(capture) = effect.capture {
                    R::captured_projection(effect.html, capture)
                } else if effect.literal {
                    R::context_literal(effect.html)
                } else {
                    effect.html.into()
                }),
                None => Ok((String::new()).into()),
            }
        }

        Node::ResetCycle { id, .. } => {
            // {% resetcycle [name] %} → `CycleNode.reset(context)`, "" (#2556).
            context.cycle_reset(id);
            Ok((String::new()).into())
        }

        Node::BlockSuperScope { super_nodes, nodes } => {
            // `{{ block.super }}` — Django's `BlockNode.super()` (#2517,
            // deferred in #2710).
            //
            // The parent body used to render HERE, before the child body was
            // entered, and the result was bound as `block.super`. Static
            // detection that the child MENTIONS `block.super` is not evidence
            // that evaluation will reach it, so a reference inside a false
            // branch ran the parent anyway: measured against Django 5.2.16,
            // `{% if show %}{{ block.super }}{% endif %}child` with `show`
            // false called the parent once here and zero times there, and a
            // parent that RAISES turned an otherwise-fine false branch into a
            // 500. Identical output, different behaviour.
            //
            // So nothing renders here. The scope carries a deferred SOURCE
            // ([`DeferredBlockSuper`], holding the parent nodes and an owned
            // loader handle) and `Context::resolve` runs it when — and each
            // time — an expression asks for `block.super`.
            //
            // `block` is still BOUND, to an empty object: `Context::bind` is
            // what clears the frame's `invalid_block_super` flag, which is how
            // `{{ block.super }}` in a base template keeps raising Django's
            // "Did you use {{ block.super }} in a base template?". The `super`
            // KEY is deliberately absent — the value comes from the deferred
            // source, and a bound copy would be a second mechanism answering
            // the same name (#1646), the eager one winning because `get` is
            // tried before `resolve`.
            let source: std::sync::Arc<dyn djust_core::context::BlockSuperSource> =
                std::sync::Arc::new(DeferredBlockSuper {
                    super_nodes: std::sync::Arc::new(super_nodes.clone()),
                    loader: loader.map(|l| l.shared_handle()),
                });
            context.with_scope(|scoped| {
                scoped.bind(
                    "block".to_string(),
                    Value::Object(Box::new(indexmap::IndexMap::new())),
                    false,
                );
                scoped.mark_safe("block.super".to_string());
                scoped.arm_block_super(source);
                render_nodes_output::<L, R>(nodes, scoped, loader)
            })
        }

        Node::IfChanged {
            origin,
            vars,
            id,
            nodes,
            else_nodes,
        } => {
            // `IfChangedNode.render` (#2517). Two forms, and the difference
            // is not cosmetic:
            //
            //   {% ifchanged %}      compares the RENDERED body
            //   {% ifchanged a b %}  compares the RESOLVED operands
            //
            // The no-operand form must therefore render the body to decide,
            // and Django then REUSES that string rather than rendering a
            // second time (`return nodelist_true_output or …`) — a body with
            // a side effect (`{% cycle %}`, a custom tag) would otherwise
            // fire twice per iteration.
            let (compare_to, rendered) = if vars.is_empty() {
                // Rendered to compare and possibly dropped: its dj-model
                // bindings are not granted.
                let body = {
                    let _bindings = crate::model_bindings::Suppress::begin();
                    render_nodes_output::<L, R>(nodes, context, loader)?
                };
                (body.to_string(), Some(body))
            } else {
                // Django resolves with `ignore_failures=True`, so a missing
                // operand compares as `None` — NOT as `string_if_invalid`,
                // and not an error. A type tag keeps `1` and `"1"` distinct,
                // which bare formatting would collapse.
                let mut parts = Vec::with_capacity(vars.len());
                for var in vars {
                    let (value, _) = get_value_safe_ignoring_failures(var.trim(), context)?;
                    context.take_provenance_flatten();
                    parts.push(ifchanged_key(&value));
                }
                (parts.join("\u{1f}"), None)
            };

            if context.ifchanged_step_in_template(id, origin.as_deref(), &compare_to) {
                match rendered {
                    Some(body) => Ok(body),
                    None => render_nodes_output::<L, R>(nodes, context, loader),
                }
            } else if else_nodes.is_empty() {
                Ok((String::new()).into())
            } else {
                render_nodes_output::<L, R>(else_nodes, context, loader)
            }
        }

        Node::Now(format) => {
            // {% now "Y-m-d" %} → current date/time
            // The process-local zone, as chrono's `Local` read it before
            // #4222: `TZ`, then `/etc/localtime`.
            let now = jiff::ZonedDateTime::now();
            Ok((django_date_format(&now, format)).into())
        }

        Node::UnsupportedTag { name, args } => {
            // Since #2549 the parser refuses an unregistered tag itself, so
            // no parsed template contains this node; it is reachable only
            // from a hand-built tree. Same message, one producer.
            Err(DjangoRustError::TemplateError(
                crate::parser::unsupported_tag_message(name, args),
            ))
        }

        Node::PartialCall {
            name,
            registry,
            site_id,
        } => {
            let _guard = RecursionGuard::enter()?;
            let registry = registry.as_ref().and_then(|r| r.upgrade()).ok_or_else(|| {
                DjangoRustError::TemplateError(format!(
                    "Partial '{name}' is not defined in the current template."
                ))
                .into_template_syntax()
            })?;
            let nodes = registry.bodies.get(name).ok_or_else(|| {
                DjangoRustError::TemplateError(format!(
                    "Partial '{name}' is not defined in the current template."
                ))
                .into_template_syntax()
            })?;
            let parent_path = context.dj_if_include_path().to_string();
            let path = match site_id {
                Some(site) => format!("{parent_path}-i{site}"),
                None => parent_path,
            };
            grow_stack(|| {
                context.with_dj_if_include_path(path, |context| {
                    context.with_template_render(|inner| {
                        render_nodes_output::<L, R>(nodes, inner, loader)
                    })
                })
            })
        }
        Node::PartialDef {
            inline, children, ..
        } => {
            if *inline {
                render_nodes_output::<L, R>(children, context, loader)
            } else {
                // A definition is known to produce no output, so it must not
                // introduce an opaque placeholder into source projections.
                Ok(R::context_neutral(String::new()))
            }
        }
        Node::BlockCustomTag {
            name,
            args,
            children,
        } => {
            if R::TRACKED && crate::registry::is_core_root_layout(name)? {
                let body = {
                    let _bindings = (!crate::registry::block_handler_emits_body(name))
                        .then(crate::model_bindings::Suppress::begin);
                    render_nodes_output::<L, R>(children, context, loader)?
                };
                context.take_provenance_flatten();
                let resolved = resolve_block_tag_args(name, args, context);
                context.take_provenance_flatten();
                let mut values = bridged_context_map(context)?;
                // The same typed-operand channel the ordinary block call gets (#3768): the
                // layout handlers are registered inside the typed-operand wrapper, which
                // blanks an operand the engine could not resolve (#3871) by reading it.
                if crate::registry::block_handler_wants_typed_args(name) {
                    let only = crate::registry::block_handler_typed_standins_only(name);
                    add_typed_operands(&mut values, args, context, only);
                }
                let raw = context.render_raw_py_objects();
                let (html, copies) = crate::registry::call_core_root_layout(
                    name,
                    &resolved,
                    &body.to_string(),
                    &values,
                    raw.as_deref(),
                )?;
                return Ok(body.core_root_layout(html, &copies));
            }
            // Body render + arg resolution + the registry call live in ONE
            // helper shared with `sibling_updates` (#2547). Arg resolution
            // goes through the SAME shared `resolve_tag_arg` as
            // `Node::AssignTag` — this arm used to carry a hand-copied twin
            // that skipped the JSON encoding, collapsing list/object args to
            // "[List]" / "[Object]" (CLAUDE.md #1646, #2042) — and honours
            // the handler's `RESOLVE_ARG_POSITIONS` policy like the other two
            // registries. A standalone render has no sibling to hand
            // bindings to, so they are dropped here, as the AssignTag arm
            // below drops its updates.
            let (html, _bindings) = call_block_custom_tag(name, args, children, context, loader)?;
            Ok((html).into())
        }

        Node::AssignTag { name, args } => {
            // When an AssignTag is rendered individually (outside of
            // render_nodes_with_loader_mut's sibling-aware loop) we still
            // invoke the handler for its side-effects but discard the
            // result — there's no way to propagate context mutations
            // without a sibling to pass them to. Emits empty string.
            //
            // Resolve args (JSON-aware) honoring RESOLVE_ARG_POSITIONS,
            // as in render_nodes_with_loader_mut (#2041).
            let resolved_args = plain_args(resolve_assign_tag_args(name, args, context));
            context.take_provenance_flatten();
            // #2710: through the ONE bridge, so a deferred `block.super` is
            // materialised for the flat map Python resolves against.
            let context_map = bridged_context_map(context)?;
            // Forward raw-Python sidecar (#1167).
            let raw_py = context.render_raw_py_objects();
            let _bindings = crate::model_bindings::Suppress::begin();
            crate::registry::call_assign_handler_with_py_sidecar(
                name,
                &resolved_args,
                &context_map,
                raw_py.as_deref(),
            )
            .map_err(|e| handler_call_error("Assign tag", name, e))?;
            Ok((String::new()).into())
        }

        Node::CustomTag { name, args } => {
            // Call Python handler for custom tags (e.g., {% url %}, {% static %})
            //
            // The handler is looked up in the registry and called with:
            // - args: The raw arguments from the template tag
            // - context: The current template context (converted to Python dict)
            //
            // The handler must return a string to be inserted in the output.

            // First, resolve any variable references in args.
            // For scalar values (strings, ints, floats, bools) we inline
            // the value.  For lists and objects we serialize to JSON so the
            // Python handler can recover the structured data from the arg
            // string (plain `.to_string()` would produce the opaque
            // placeholders "[List]" / "[Object]"). The JSON encoding is the
            // shared module-level `value_to_arg_string` — the single source
            // of truth for all three tag-dispatch paths (#1646, #2042). This
            // path keeps its own filter-aware `get_value` resolver (e.g.
            // `x|upper`), unlike the plain-context-lookup `resolve_tag_arg`
            // shared by AssignTag / BlockCustomTag.
            //
            // A handler may DECLARE `RESOLVE_ARG_POSITIONS` and take some
            // positions as literal TOKENS instead (#2423). Both rules apply,
            // in that order, through `resolve_custom_tag_args` — inside
            // `call_custom_tag`, the ONE site shared with `sibling_updates`
            // (#2547). A standalone render has no sibling to hand bindings
            // to, so they are dropped here, as the AssignTag arm above drops
            // its updates.
            let (html, _bindings) = call_custom_tag(name, args, context)?;
            Ok((html).into())
        }

        Node::RawBlockCustomTag { name, args, body } => {
            // The raw-body kind (#2558). A standalone render has no sibling
            // to hand bindings to, so they are dropped here, exactly as the
            // `Node::CustomTag` arm above drops its own.
            let (html, _bindings) = call_raw_block_tag(name, args, body, context)?;
            Ok((html).into())
        }

        Node::Language { expr, children } => {
            render_language_scope::<L, R>(expr, children, context, loader)
        }

        Node::Timezone { expr, children } => {
            render_timezone_scope::<L, R>(expr, children, context, loader)
        }

        Node::Localize { use_l10n, children } => {
            // Django's `LocalizeNode` toggles `context.use_l10n` and
            // restores it after (`l10n.py:31-36`); the restore runs on the
            // error path too. A lexical scope entered and exited in the
            // same call frame needs no Context plumbing — one thread-local
            // stack is the whole mechanism (#2558).
            // The pop runs from `Drop`, so it also runs when a child PANICS
            // and the stack unwinds. A plain push/render/pop leaks the flag
            // onto the thread on the panic path, and these are thread-locals
            // on a pooled worker thread — the next render on that thread
            // would inherit a stale `localize` state.
            USE_L10N_STACK.with(|s| s.borrow_mut().push(*use_l10n));
            let _guard = UseL10nGuard;
            render_nodes_output::<L, R>(children, context, loader)
        }

        Node::LocalTime { use_tz, children } => {
            // Django's `LocalTimeNode` toggles `context.use_tz` (`tz.py:92-106`).
            // `off` clears the active zone so aware datetimes stop converting
            // inside the block; `on` leaves whatever the render env pushed
            // (the restore is the saved value either way).
            // Restored from `Drop` so the saved zone comes back on the PANIC
            // path too — see the `Localize` arm above.
            let _guard = if *use_tz {
                None
            } else {
                let prev = crate::timezone::active_timezone_name();
                crate::timezone::set_active_timezone(None);
                Some(ActiveTimezoneGuard { prev })
            };
            render_nodes_output::<L, R>(children, context, loader)
        }
    }
}

/// [`evaluate_condition`] with Django's `IfNode.render` error policy.
///
/// ```python
/// try:
///     match = condition.eval(context)
/// except VariableDoesNotExist:
///     match = None
/// ```
///
/// `{% if %}` — alone among the constructs that take a filtered operand — turns
/// an unresolvable variable into a FALSY condition rather than a render error.
/// `{{ }}`, `{% for %}`, `{% with %}` and `{% ifchanged %}` all propagate,
/// verified against Django 5.2 (`scratch` probe in #2328).
///
/// The catch is narrow on purpose: Django does NOT catch the `ValueError` an
/// unparseable filter argument raises, so `{% if p|center:"nope" %}` still
/// fails. That is why the resolve miss carries its own error variant — with one
/// "template error" kind, this would swallow genuine failures too.
///
/// Applied to djust's own `{% if %}`-shaped inline conditional as well: two
/// spellings of one construct answering differently is the drift this codebase
/// keeps paying for (#1646).
/// The Python type name CPython puts in `'X' object is not iterable` (#2382).
///
/// A thin alias for [`filters::python_type_name`] since #2451, and the alias
/// is the point: this function WAS a four-arm copy of that question, and #2451
/// needed the same answer for seven filters. Two spellings of one fact is the
/// drift this codebase keeps paying for (#1646), so there is one.
///
/// The four shapes the copy covered are exactly the ones that reach
/// `{% for %}`'s refusal arm — `String`, `Object`, `DictView`, `List` and
/// `Tuple` are normalised or iterated above, and `Missing` / `None` take
/// Django's empty branch — so the wider answer is unreachable from here and
/// every message this arm can emit is byte-identical to what it emitted
/// before. `test_the_for_refusal_messages_are_unchanged_by_the_unification`
/// is the pin.
fn python_type_name_for_iteration(value: &Value) -> &str {
    filters::python_type_name(value)
}

/// Everything beside its loop variables that a loop body's output depends on.
/// Both loop caches key on it.
fn loop_environment(ctx: &Context) -> String {
    format!(
        "{}\u{1f}{}\u{1f}{}\u{1f}{}\u{1f}{:?}\u{1f}{:?}\u{1f}{:?}\u{1f}{:?}\u{1f}{}\u{1f}{:?}",
        ctx.autoescape(),
        ctx.string_if_invalid(),
        dj_if_markers_enabled(ctx),
        ctx.auto_call(),
        crate::timezone::active_timezone_name(),
        djust_core::locale::number_format(),
        djust_core::locale::unlocalized_number_format(),
        USE_L10N_STACK.with(|stack| stack.borrow().last().copied()),
        django_6_or_later(),
        crate::registry::active_language(),
    )
}

fn evaluate_condition_for_if(condition: &str, context: &Context) -> Result<bool> {
    match evaluate_condition(condition, context) {
        Err(DjangoRustError::VariableDoesNotExist(_)) => Ok(false),
        other => other,
    }
}

/// Where `operators` occur in a condition outside its quoted literals, in
/// order. At one place the operator listed first wins.
pub(crate) fn find_operators<'a>(condition: &str, operators: &[&'a str]) -> Vec<(usize, &'a str)> {
    let mut found = Vec::new();
    let mut quote: Option<u8> = None;
    let bytes = condition.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let byte = bytes[i];
        if let Some(open) = quote {
            if byte == b'\\' {
                i += 1;
            } else if byte == open {
                quote = None;
            }
        } else if byte == b'"' || byte == b'\'' {
            quote = Some(byte);
        } else if let Some(operator) = operators
            .iter()
            .find(|operator| bytes[i..].starts_with(operator.as_bytes()))
        {
            found.push((i, *operator));
            // The closing space may open the next operator.
            i += operator.trim_end().len();
            continue;
        }
        i += 1;
    }
    found
}

/// One side of a comparison: a value, or itself a condition
/// (`a == b == c`, `x in y == z`, `a == not b`).
fn condition_operand(operand: &str, context: &Context) -> Result<Value> {
    let operand = operand.trim();
    let nested = operand.starts_with("not ")
        || !find_operators(
            operand,
            &[" in ", " is ", "==", "!=", ">=", "<=", " > ", " < "],
        )
        .is_empty();
    if nested {
        return Ok(Value::Bool(evaluate_condition(operand, context)?));
    }
    get_value_ignoring_failures(operand, context)
}

fn evaluate_condition(condition: &str, context: &Context) -> Result<bool> {
    let condition = condition.trim();

    // Handle simple boolean values
    if condition == "true" || condition == "True" {
        return Ok(true);
    }
    if condition == "false" || condition == "False" {
        return Ok(false);
    }

    // Lowest precedence first. Operators inside a quoted literal are text.
    if let Some(pos) = find_operators(condition, &[" or "]).first() {
        let (left, right) = (&condition[..pos.0], &condition[pos.0 + 4..]);
        return Ok(evaluate_condition(left, context)? || evaluate_condition(right, context)?);
    }
    if let Some(pos) = find_operators(condition, &[" and "]).first() {
        let (left, right) = (&condition[..pos.0], &condition[pos.0 + 5..]);
        return Ok(evaluate_condition(left, context)? && evaluate_condition(right, context)?);
    }

    // Handle variable lookups
    if let Some(value) = context.get(condition) {
        return Ok(value.is_truthy());
    }

    // Handle negation
    if let Some(rest) = condition.strip_prefix("not ") {
        return Ok(!evaluate_condition(rest, context)?);
    }

    // Handle "in" operator: {% if item in list %}
    // Django parses these left to right, so the LAST one is the outermost:
    // `a == b == c` is `(a == b) == c`.
    if let Some(&(pos, membership)) = find_operators(condition, &[" not in ", " in "]).last() {
        let needle = condition_operand(&condition[..pos], context)?;
        let haystack = condition_operand(&condition[pos + membership.len()..], context)?;
        let result: Result<bool> = match haystack {
            Value::List(items) | Value::Tuple(items) | Value::NamedTuple { items, .. } => {
                Ok(items.iter().any(|item| values_equal(&needle, item)))
            }
            // `'a' in d.keys()` / `1 in d.values()` / `('a', 1) in
            // d.items()` all work in Python, by the same element
            // comparison a list uses (#2340).
            Value::DictView { items, .. } => {
                Ok(items.iter().any(|item| values_equal(&needle, item)))
            }
            // A CARRIED collection, by the same element comparison
            // (#2477/#2489). `{% if tag in tags %}` over a `set` is
            // ordinary Django, and it worked here by ACCIDENT before the
            // carrier existed: a truthy set crossed as
            // `Value::String("{'a'}")` and fell to the `Value::String`
            // arm, which is a SUBSTRING match — so `{% if 'a' in tags %}`
            // was true for `{'ab'}` too, and for the characters of the
            // repr's punctuation. The element comparison is Python's.
            //
            // An `Encoded` with no items (a `datetime`, a `complex(0)`,
            // a zero-`__len__` class) falls through to `_ => false`, which
            // is what `x in dt` does in Python: `TypeError`, and djust's
            // `if` fails soft rather than raising.
            //
            // A live handle with no items — a one-shot iterator, an
            // unbounded collection — is walked here through the handle
            // (#2674), stopping at the FIRST match as Python's `in`
            // does: `{% if 1 in g %}{{ g|join:"," }}` over `iter([1, 2])`
            // is `T|2` in Django, and consuming the whole iterator to
            // answer the membership test would make it `T|`.
            //
            // FAILS SOFT, like every other arm here and like Django:
            // `smartif`'s `infix.eval` wraps the operator in a bare
            // `except Exception: return False`, so a raising `__next__`
            // or an iterable past the cap makes `{% if x in g %}` False
            // rather than 500-ing the page. The first version of this arm
            // propagated, which contradicted the comment six lines above
            // it — the operand that used to reach `_ => false` now had a
            // path that raised (PR #2691 review).
            //
            // Asked of PYTHON first when the type defines `__contains__`
            // (#2695): `987654321 in range(10**9)` is arithmetic there
            // and nine hundred million element comparisons here, so the
            // walk below is the fallback for objects Python itself would
            // walk — which is also what keeps the one-shot behaviour
            // above exactly as described.
            Value::Encoded(ref e) if e.items.is_none() && e.live.is_some() => {
                match e
                    .live_contains(&needle)
                    .or_else(|| e.consume_live_match(|item| values_equal(&needle, item)))
                {
                    Some(Ok(found)) => Ok(found),
                    // The handle's own `in` raised (a model handle has no `__contains__`):
                    // false for `not in` as well, as in Django's smart-if.
                    Some(Err(_)) | None => return Ok(false),
                }
            }
            Value::Encoded(ref e) if e.items.is_some() => Ok(e
                .items
                .as_ref()
                .is_some_and(|items| items.iter().any(|item| values_equal(&needle, item)))),
            Value::String(s) | Value::SafeString(s) | Value::ModelName(s, _) => {
                if let Value::String(n) | Value::SafeString(n) | Value::ModelName(n, _) = &needle {
                    Ok(s.contains(n.as_str()))
                } else {
                    return Ok(false);
                }
            }
            // A serialized model is not a container: `x in model` raises in Python, and
            // smart-if reads the raise as false for `in` AND for `not in`, so this returns
            // rather than flowing into the negation below.
            ref model @ Value::Object(_) if model.model_str().is_some() => return Ok(false),
            Value::Object(map) => {
                // Django: "x in dict" checks dict keys — BY VALUE, as
                // Python does, not by `Display` (#2339).
                //
                // This used to be `map.contains_key(&needle.to_string())`,
                // so `{% if 0 in d %}` opened on a `"0"` key: a gate
                // deciding on a coincidence of formatting. It was left
                // that way on the premise that djust's wire format
                // coerced every dict key to a string, making the
                // coercion the only thing keeping `{% if pk in d %}`
                // working against an int-keyed mapping.
                //
                // The premise was false. The render path has no JSON hop
                // — the live Python dict reaches PyO3 directly — so an
                // int-keyed dict was never string-keyed here; it was not
                // a `Value::Object` at ALL, and `{% if pk in d %}`
                // answered False on it already. Now that `ObjectKey`
                // carries the key's type, both answers are Python's at
                // once. See `crates/djust_core/src/object_key.rs`.
                //
                // A needle Python could not hash either (a list, a dict)
                // yields `None` and misses, rather than matching
                // something by its text.
                //
                // A QuerySet's row is a map here and a model in Python (#4502): the
                // keys that are models are compared with it.
                if needle.model_str().is_some() {
                    let found = map.keys().any(|key| match key {
                        djust_core::ObjectKey::Other(other) => values_equal(&needle, &other.value),
                        _ => false,
                    });
                    return Ok(found == (membership == " in "));
                }
                let Some(key) = djust_core::ObjectKey::from_value(&needle) else {
                    // Python raises for an unhashable needle. Django's
                    // smart-if makes both in and not-in false on errors.
                    return Ok(false);
                };
                // An object's key form is its text; the object keys of the map
                // are compared as `==` compares two values.
                Ok(map.contains_key(&key)
                    || matches!(needle, Value::Encoded(_))
                        && map.keys().any(|key| match key {
                            djust_core::ObjectKey::Other(other) => {
                                values_equal(&needle, &other.value)
                            }
                            _ => false,
                        }))
            }
            _ => return Ok(false),
        };
        let contains = result?;
        return Ok(if membership == " not in " {
            !contains
        } else {
            contains
        });
    }

    // `is not` and `>=` come before the operators they contain.
    const COMPARISONS: [&str; 8] = [" is not ", " is ", "==", "!=", ">=", "<=", " > ", " < "];
    if let Some(&(pos, operator)) = find_operators(condition, &COMPARISONS).last() {
        let left = condition_operand(&condition[..pos], context)?;
        let right = condition_operand(&condition[pos + operator.len()..], context)?;
        // `is_some_and`, not a default (#2338): a pair with no ordering is
        // `None`, and Django answers False for it in either direction.
        return Ok(match operator {
            "==" => values_equal(&left, &right),
            "!=" => !values_equal(&left, &right),
            " is " => values_identity(&left, &right),
            " is not " => !values_identity(&left, &right),
            ">=" => try_compare(&left, &right).is_some_and(|c| c >= 0),
            "<=" => try_compare(&left, &right).is_some_and(|c| c <= 0),
            " > " => try_compare(&left, &right).is_some_and(|c| c > 0),
            _ => try_compare(&left, &right).is_some_and(|c| c < 0),
        });
    }

    // A bare filter expression is a VALUE, not an operator form: nothing above
    // matched because there is no operator to match, and defaulting to `false`
    // made `{% if p|slice:":1" %}` take the `{% else %}` branch on a non-empty
    // list (#2325). Django resolves the condition with a `FilterExpression`
    // and tests its truthiness.
    //
    // Deliberately LAST, not next to the `context.get(condition)` arm above:
    // an operator form can contain a pipe too (`{% if p|length == 3 %}`,
    // `{% if not p|slice:":0" %}`), and both of those already work by reaching
    // their own arm first. Resolving on the presence of a `|` any earlier
    // would capture them and hand `get_value` a whole comparison to look up as
    // one variable name.
    // Nothing above matched, so this condition is not an operator form at all
    // — it is a VALUE, and Django tests its truthiness after resolving it with
    // a `FilterExpression`. Returning a bare `false` here instead is what made
    // `{% if p|slice:":1" %}` take the `{% else %}` branch on a non-empty list
    // (#2325); the `context.get(condition)` arm near the top of this function
    // only ever handled a plain variable name.
    //
    // Deliberately LAST. Every operator form reaches its own arm first, which
    // is what keeps `{% if p|length == 3 %}` and `{% if not p|slice:":0" %}`
    // working — resolving any earlier would hand `get_value` a whole
    // comparison to look up as one variable name. Position is the guard here,
    // so this needs no "does it contain a pipe" test of its own: an unmatched
    // condition with no pipe resolves through the same path and yields
    // `Value::Missing` (falsy) exactly as the old `Ok(false)` did, while one
    // backed by the raw-Python sidecar now answers like `{{ }}` does rather
    // than being silently false.
    Ok(get_value_ignoring_failures(condition, context)?.is_truthy())
}

/// Register the sub-path aliases for ONE multi-assignment binding tag
/// (`{% with %}`, `{% include … with %}`), after every bind in it has run.
///
/// `pending` is `(bound name, already-expanded target path)`; `bound` is every
/// name this tag assigns.
///
/// # The exclusion, and why it is not a nicety
///
/// An alias is looked up in the NEW context's `safe_keys`, while its target
/// path describes the OUTER context. Every later rebinding retires it —
/// `Context::revoke_safe_subtree` sweeps the alias TARGETS — but a rebinding
/// that happened EARLIER IN THE SAME TAG cannot be swept, because the alias
/// did not exist yet. So:
///
/// ```text
/// {% with a=p b=a %}{{ b }}{% endwith %}     p marked, outer a hostile
/// ```
///
/// binds `a` to `p`'s marked value (`set_safety("a", true)` — the NAME `a` is
/// now marked in the new context) and binds `b` to the OUTER `a`, which is
/// hostile. An alias `b -> a` then reads `a`'s BRAND-NEW mark and `{{ b }}`
/// went to the page RAW. Measured; Django escapes.
///
/// The rule that closes it is about the OPERATION rather than the values
/// (#2129): **an alias may not target a name this same binding tag rebinds.**
/// Skipping costs only over-escaping, which is the direction to fail in.
fn register_binding_aliases(ctx: &mut Context, pending: Vec<(String, String)>, bound: &[&str]) {
    for (name, target) in pending {
        let head = target.split('.').next().unwrap_or(target.as_str());
        if bound.contains(&head) {
            continue;
        }
        ctx.set_alias(name, target);
    }
}

/// The expression, when it is a BARE DOTTED PATH into the context — and
/// therefore NAMES the very value a binding is about to bind (#2375).
///
/// This is the guard on every [`Context::set_alias`] call, and it is a
/// security boundary rather than a tidiness check. An alias asserts
/// "`name` IS the value at `<path>`", and [`Context::is_safe`] then resolves
/// `name.<rest>` against `safe_keys` as `<path>.<rest>`. That is true for
/// `{% with q=p %}` and FALSE the moment anything transforms the value:
///
/// * a FILTER — `{% with q=p|dictsort:"a" %}` reorders, `|slice` shifts, so
///   `q.0` is not `p.0`. `_collect_safe_keys` wrote the marks against the
///   ORIGINAL order, and resolving through them would grant a mark belonging
///   to a DIFFERENT element. For a dict whose keys are user data that is a
///   live XSS, not a theoretical one — the same shape #2334 refused the loop
///   mapping for;
/// * a LITERAL or an operator — there is no context path to alias at all.
///
/// So: every segment is `[A-Za-z0-9_]`, non-empty, and the FIRST segment
/// starts with a letter or `_`. A leading digit is refused because `5` and
/// `5.5` are literals, not paths; a numeric segment LATER is fine and
/// necessary, since `_collect_safe_keys` spells a list's marks positionally
/// (`p.0.a`).
///
/// Refusing too much costs only over-escaping, which is the direction to fail
/// in; refusing too little emits raw HTML.
fn bare_dotted_path(expr: &str) -> Option<&str> {
    let expr = expr.trim();
    let mut segments = expr.split('.');
    let first = segments.next()?;
    let head_ok = first
        .chars()
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_');
    let all_ok = expr
        .split('.')
        .all(|seg| !seg.is_empty() && seg.chars().all(|c| c.is_ascii_alphanumeric() || c == '_'));
    (head_ok && all_ok).then_some(expr)
}

/// Django's `Variable.__init__` LITERAL branch — the ONE place a bare token is
/// recognized as a literal, and the ONE place the safety grant one carries is
/// minted (#2376).
///
/// Returns `(value, is_safe)`, or `None` when the token is a variable LOOKUP.
///
/// # Why one function
///
/// djust had two resolvers that could see a bare token — `get_value_safe`
/// (the `{% if %}` / `{% with %}` / `{% firstof %}` / `{% cycle %}` operand
/// channel) and the `Node::Variable` / `Node::InlineIf` emit arms — and only
/// the first had literal arms at all. So `{% if "<b>" %}` was right,
/// `{% with q="<b>" %}` resolved, and `{{ "<b>" }}` rendered the EMPTY STRING:
/// the text vanished rather than appearing escaped. `{{ 5 }}` and `{{ 5.5 }}`
/// were empty for the same reason — the defect is the whole literal surface,
/// not the quoted spelling the issue happened to name. Same
/// two-resolvers-one-blind split #2347 found for `True` / `False` / `None`,
/// and the cure is the same: state the rule once and call it from both.
///
/// # The grant
///
/// `Variable.__init__` ends its quoted branch with
/// `self.literal = mark_safe(unescape_string_literal(var))`, so a quoted
/// literal IS `SafeData` and `{{ "<b>" }}` renders LIVE markup in Django. That
/// is why this returns a bool rather than a bare `Value`: resolving the
/// literal WITHOUT the grant renders `&lt;b&gt;`, a third answer that is
/// neither the bug's nor Django's. The two belong in one change and therefore
/// in one function.
///
/// It is not a new attack surface. The string being marked is the TEMPLATE
/// AUTHOR's own source text, never context data — a template built from user
/// input is already an RCE, in Django exactly as here.
///
/// A NUMBER is not marked. Django only calls `mark_safe` on the quoted branch,
/// and a number has no markup to protect anyway.
///
/// # Django's order, and why the `.` and `e` test comes first
///
/// ```text
/// if "." in var or "e" in var.lower():
///     self.literal = float(var)
///     if var[-1] == ".":      # "2." is invalid
///         raise ValueError
/// else:
///     self.literal = int(var)
/// ```
///
/// The `e`/`.` gate is what keeps `inf` and `nan` — which BOTH `float()` and
/// Rust's `f64` parser accept — from becoming literals: neither carries a `.`
/// or an `e`, so both take the `int` arm, fail, and resolve as variables.
/// Measured against Django 5.2.16: `{{ inf }}` renders empty in both engines.
/// Dropping the gate and parsing `f64` first would silently turn a variable
/// named `inf` into a float, which is why the gate is reproduced rather than
/// simplified.
///
/// # Known narrower than Django, deliberately
///
/// Python's `int()` / `float()` accept digit separators (`1_000`) and
/// non-ASCII digits; Rust's parsers do not. Those tokens stay variable
/// lookups and render empty, which is what they did before this function
/// existed — narrower is the direction a literal recognizer may fail in,
/// because the alternative is inventing a value Django would not.
pub(crate) fn django_literal(expr: &str) -> Option<(Value, bool)> {
    // The `_("…")` translatable literal (#2558, `base.py:833-840`). Django
    // marks the inner literal SAFE and translates at resolve time, doubling
    // `%` first — `{{ _("100%") }}` renders `100%%` on Django, its own quirk
    // (`base.py:862`: the doubling is undone by `TranslateNode`, not by the
    // variable). Reproduced, not "fixed". The translator is consulted per
    // RENDER so the active language is read live; with none installed the
    // %-doubled msgid comes back, which is Django's `USE_I18N=False`
    // answer (`gettext_lazy` with no activation).
    if expr.starts_with("_(") && expr.ends_with(')') && expr.len() > 4 {
        let inner = &expr[2..expr.len() - 1];
        let quote = inner.chars().next()?;
        if (quote == '"' || quote == '\'') && inner.len() >= 2 && inner.ends_with(quote) {
            let unescaped = inner[quote.len_utf8()..inner.len() - quote.len_utf8()]
                .replace(&format!("\\{quote}"), &quote.to_string())
                .replace("\\\\", "\\");
            let msgid = unescaped.replace('%', "%%");
            let translated =
                crate::registry::translate_msgid(&msgid).unwrap_or_else(|| msgid.clone());
            return Some((Value::String(translated), true));
        }
    }
    if expr.contains('.') || expr.contains(['e', 'E']) {
        // `"2."` is invalid — Django re-raises after the successful `float()`.
        if !expr.ends_with('.') {
            if let Ok(f) = expr.parse::<f64>() {
                return Some((Value::Float(f), false));
            }
        }
    } else if let Ok(i) = expr.parse::<i64>() {
        return Some((Value::Integer(i), false));
    } else if let Some(digits) = big_int_literal(expr) {
        // Python's `int()` has no width, so `{{ 99999999999999999999999 }}`
        // renders every digit in Django. Past `i64` that is a `Value::BigInt`,
        // whose invariant is "`str(int)` — an optional `-` then ASCII digits",
        // which `big_int_literal` establishes rather than assumes.
        return Some((Value::BigInt(digits), false));
    }

    // The quoted literal. Django's `unescape_string_literal` requires a
    // matching quote at BOTH ends; a lone `"` never arrives, because Django's
    // own `FilterExpression` refuses to parse it (`Could not parse the
    // remainder`) — measured, not assumed — so a two-character minimum is the
    // real contract and the slice below cannot underflow.
    let quote = expr.chars().next()?;
    if (quote != '"' && quote != '\'') || expr.len() < 2 || !expr.ends_with(quote) {
        return None;
    }
    let inner = &expr[quote.len_utf8()..expr.len() - quote.len_utf8()];
    // `s[1:-1].replace(r"\<quote>", quote).replace(r"\\", "\\")`, in Django's
    // order.
    //
    // The order is NOT observable, and that is measured rather than assumed:
    // over every string on `{a, \, "}` up to length 6 the two orders differ
    // for 113 of them, and Django's own `FilterExpression` parses ZERO — every
    // distinguishing shape contains `\\"`, at which `strdq` terminates the
    // constant and the remainder fails to parse. So there is deliberately no
    // test that pins the order, and `test_the_unescape_order_is_unobservable`
    // is the proof of why rather than the absence of one: gating this order
    // off is a provable semantic no-op, not missing coverage.
    //
    // Django's order is kept anyway. A future lexer change that admitted the
    // `\\"` shape would make it observable, and matching the reference
    // implementation costs nothing.
    let unescaped = inner
        .replace(&format!("\\{quote}"), &quote.to_string())
        .replace("\\\\", "\\");
    Some((Value::String(unescaped), true))
}

/// A filter ARGUMENT that is an `_()` literal, translated (#2558).
///
/// The filter-argument channel strips surrounding quotes before it reaches
/// the filters, so `_("Password")` arrives WHOLE and never hits
/// [`django_literal`] the way a `{{ }}` expression does. ONE helper, called
/// at the ONE entry every builtin filter's argument flows through
/// (`filters::apply_filter_full_safe`) plus the custom-filter literal arm
/// (`filter_registry.rs`, which already consults `django_literal`) — so a
/// fourth arg site cannot appear blind (the #1125 count-pin in
/// `test_i18n_tags_bridge_2558.py` enforces the call).
///
/// `Some(translated)` only for the exact `_(`…`)` shape; every other
/// argument (quoted literal, bare name, number) passes through unchanged.
pub(crate) fn translate_underscore_arg(arg: &str) -> Option<String> {
    if !arg.starts_with("_(") || !arg.ends_with(')') || arg.len() <= 4 {
        return None;
    }
    match django_literal(arg) {
        // The `safe` grant is irrelevant on this channel; only the value is.
        Some((Value::String(translated), _)) => Some(translated),
        _ => None,
    }
}

/// `[-]digits` too large for `i64`, as [`Value::BigInt`] requires (#2260).
///
/// Only reached after the `i64` parse has failed, so a `Some` here really is
/// "past `i64`". A leading `+` is STRIPPED rather than kept: `BigInt`'s
/// `Display` writes its string back verbatim, and Django renders `int("+1…")`
/// without the sign.
fn big_int_literal(expr: &str) -> Option<String> {
    let (sign, body) = match expr.strip_prefix('-') {
        Some(rest) => ("-", rest),
        None => ("", expr.strip_prefix('+').unwrap_or(expr)),
    };
    if body.is_empty() || !body.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    // `int("007")` is `7`; keeping the zeros would render a number Django
    // does not. Strip them, and keep one digit so `"000"` stays `"0"`.
    let trimmed = body.trim_start_matches('0');
    let body = if trimmed.is_empty() { "0" } else { trimmed };
    Some(format!("{sign}{body}"))
}

/// [`get_value`] under Django's `ignore_failures=True` (#2528, ADR-027).
///
/// `FilterExpression.resolve` (`base.py:720-726`) turns a resolution failure
/// into **None** rather than `string_if_invalid` when the caller passes
/// `ignore_failures=True`, and exactly five tags do: `{% if %}`
/// (`defaulttags.py:886`), `{% for %}` (`:194`), `{% cycle %}` (`:153`),
/// `{% firstof %}` (`:271`) and `{% regroup %}` (`:365`, `:368`).
///
/// **Every other operand resolves STRICTLY**, and that set is not a detail:
/// `{% with %}`, `{% include … with %}`, a tag's own arguments and a filter's
/// arguments all pass the default `ignore_failures=False`, so a miss there is
/// `string_if_invalid` and NOT `None`. The first version of #2539 applied the
/// substitution inside the shared pipe branch, which claimed all of them —
/// making `{% with x=y|default_if_none:'D' %}` render `D` where Django renders
/// the empty string.
fn get_value_ignoring_failures(expr: &str, context: &Context) -> Result<Value> {
    get_value_safe_inner(expr, context, true).map(|(value, _)| value)
}

/// [`get_value_safe`] under Django's `ignore_failures=True` — see
/// [`get_value_ignoring_failures`] for which callers may use it.
fn get_value_safe_ignoring_failures(expr: &str, context: &Context) -> Result<(Value, bool)> {
    get_value_safe_inner(expr, context, true)
}

/// Resolve a template reference with the renderer's own FilterExpression rules.
/// Used by compiled lazy-container planning; no second expression grammar.
pub fn resolve_template_reference(expr: &str, context: &Context) -> Result<Value> {
    get_value(expr, context)
}

fn get_value(expr: &str, context: &Context) -> Result<Value> {
    // Thin wrapper that discards the runtime-safe flag. Most callers
    // (condition operators, progress-bar math, etc.) only need the `Value`
    // and never reach the auto-escape decision, so they stay on this
    // signature. The `{% firstof %}` / `{% cycle %}` emit path uses
    // `get_value_safe` directly to honour runtime SafeStrings (#1672).
    // Mirrors the `apply_filter_full` / `apply_filter_full_safe` shape in
    // `filters.rs` — single pipe-loop source of truth, no parallel drift.
    let result = get_value_safe(expr, context).map(|(value, _)| value);
    context.take_provenance_flatten();
    result
}

/// Like [`get_value`] but also reports whether the produced value is a runtime
/// ``SafeString`` (a custom filter that ``mark_safe()``d its output at runtime).
///
/// `runtime_safe` tracks the LAST filter's runtime safeness: a later
/// plain-returning filter re-taints (resets to false), matching Django's
/// final-value escape semantics and the Variable/InlineIf render arms (#1660).
///
/// NOTE (#1672, parallel-path threading per CLAUDE.md #1646): the
/// `{% firstof %}` / `{% cycle %}` emit path consumes this bool to skip
/// auto-escaping for a runtime-SafeString value — closing the parity gap
/// where the old `get_value` dropped the flag (over-escape, fail-SAFE / no
/// XSS) while the Variable/InlineIf arms honoured it. The bool originates ONLY
/// from `apply_filter_full_safe`, which returns `true` solely for a genuine
/// `str`-subclass with `__html__` (the #1660 XSS-hardened check), so this can
/// only ever mark MORE values safe — never under-escape a plain value.
fn get_value_safe(expr: &str, context: &Context) -> Result<(Value, bool)> {
    get_value_safe_inner(expr, context, false)
}

/// The shared body of the four resolvers above. `ignore_failures` is Django's
/// `FilterExpression.resolve` parameter and is threaded rather than read from
/// the flag, because it is a property of the CALLER's tag, not of the render.
fn get_value_safe_inner(
    expr: &str,
    context: &Context,
    ignore_failures: bool,
) -> Result<(Value, bool)> {
    // Handle pipe filters in expressions (e.g., "project.id|stringformat:\"s\"")
    //
    // The split is QUOTE-AWARE (#2409). `expr.contains('|')` and
    // `splitn(2, '|')` cut `{% if p|cut:"a|b" %}` inside its own quoted
    // argument, and the loop below took the first colon so
    // `{% for x in p|cut:"a":"b" %}` silently accepted a SECOND argument that
    // Django's lexer refuses. Both sites — this one and
    // `parser::parse_filter_specs` — go through `filter_lexer` rather than
    // carrying a copy of the rule each (#1646); a `{{ }}`-only fix would have
    // left `{% if %}`, `{% for %}` and `{% with %}` over-permissive, which is
    // what #2409's measurement across the four shapes shows.
    let pipe_parts = crate::filter_lexer::split_pipes(expr);
    if pipe_parts.len() > 1 {
        let var_name = pipe_parts[0].trim();

        // Resolve the base variable, KEEPING its safety flag (#2416).
        //
        // Track the LAST filter's runtime safeness, mirroring the Variable arm
        // (#1660). A plain-returning filter after a runtime-safe one re-taints.
        // Seeded with the base's own safety so this arm carries Django's input
        // term too (#2274) — the third of the three sites, kept in step with
        // the other two by construction (#1646).
        //
        // The seed is this RECURSIVE call rather than `context.is_safe(var_name)`
        // because the base can be a quoted LITERAL, which `Variable.__init__`
        // `mark_safe`s and `is_safe` cannot answer about — it is not a name.
        // With the name-only seed, `{% firstof "<B>"|lower %}` came out
        // ESCAPED where Django emits live markup (`lower` is registered
        // `is_safe=True`, so a safe input stays safe), while the `{{ }}` arm —
        // which seeds from `django_literal`'s own bool — was already right.
        // Same two-resolvers-one-blind split #2376 closed for the bare literal,
        // one filter along. The recursion terminates: `var_name` is
        // `split_pipes`'s FIRST part and so contains no pipe.
        let (mut value, mut runtime_safe) =
            get_value_safe_inner(var_name, context, ignore_failures)?;
        // See the Variable arm: item-level safety, seeded from the context
        // (#2283, #2287) — the third of the three sites, kept in step with the
        // other two by construction (#1646).
        let mut items_safe = context.items_are_safe(var_name);
        let input_literals = context.take_provenance_flatten();
        let capture = if input_literals.is_empty() {
            context.captured_literals(var_name)
        } else {
            Some(literal_run(input_literals))
        };
        let mut literal_blocked = capture.as_ref().is_some_and(|capture| capture.blocked);
        let mut blank_value = capture
            .as_ref()
            .and_then(|c| c.blank_html.clone())
            .map(|text| {
                (
                    Value::String(text),
                    filters::InputSafety {
                        container: runtime_safe,
                        items: items_safe,
                    },
                )
            });
        let mut literal_value = capture
            .clone()
            .and_then(|capture| capture.html)
            .map(|literal| {
                (
                    Value::String(literal),
                    filters::InputSafety {
                        container: runtime_safe,
                        items: items_safe,
                    },
                )
            });
        // Django's `ignore_failures=True` substitutes **None**, not "missing"
        // (#2528, ADR-027). `FilterExpression.resolve` (`base.py:720-726`)
        // reads
        //
        // ```python
        // except VariableDoesNotExist:
        //     if ignore_failures:
        //         obj = None
        // ```
        //
        // and every consumer of THIS function passes it: `{% if %}`
        // (`defaulttags.py:886`), `{% for %}` (`:194`), `{% cycle %}`
        // (`:153`), `{% firstof %}` (`:271`) and `{% regroup %}` (`:365`).
        // The filter chain then runs over `None` — so
        // `{% if x|default_if_none:y %}` with `x` undefined is Django's `y`
        // and was djust's "no", because the chain ran over `Value::Missing`
        // and `default_if_none` correctly refused to fire for it.
        //
        // Only the FILTERED operand is affected, which is the whole of the
        // observable difference: with no filter in the chain `Missing` and
        // `None` are both falsy to every consumer above, and substituting one
        // for the other where the value is EMITTED (`{% firstof %}`) would
        // change bytes for no Django reason.
        //
        // Shipped behind the ADR-027 flag with the rest of movement 2 (whose
        // contract was flag-OFF byte identity); unconditional since Step 5
        // (#2628) deleted the flag.
        if ignore_failures && matches!(value, Value::Missing) {
            value = Value::None;
        }
        // Django skips the entire filter chain when a missing strict operand
        // has a nonempty string_if_invalid; a fallback filter must not hide it.
        if !ignore_failures && matches!(value, Value::Missing) {
            if let Some(marker) = context.string_if_invalid_for(var_name) {
                return Ok((Value::String(marker), false));
            }
        }
        // Parse and apply filters (handles chained filters too)
        for filter_part in &pipe_parts[1..] {
            let filter_part = filter_part.trim();
            let (filter_name, raw_arg) = crate::filter_lexer::split_filter_spec(filter_part, expr)?;
            let (arg, arg_was_quoted) = match raw_arg {
                Some(raw_arg) => {
                    let was_quoted = is_quoted_arg(raw_arg);
                    let arg_str = if was_quoted {
                        raw_arg[1..raw_arg.len() - 1].to_string()
                    } else {
                        raw_arg.to_string()
                    };
                    (Some(arg_str), was_quoted)
                }
                None => (None, false),
            };

            // Thread the (Value, bool) shape out so callers in the firstof/cycle
            // emit path can honour runtime SafeStrings (#1672, follow-up to
            // #1660). Built-ins report it too, for the four whose safety is
            // per-call rather than per-name (`filters::builtin_produced_safe`).
            let replay = replayable_filter(filter_name, raw_arg, context);
            let (new_value, produced_safe) = filters::apply_filter_with_projections(
                filter_name,
                &value,
                arg.as_deref(),
                Some(context),
                arg_was_quoted,
                // Django's `needs_autoescape` input term (#2284) — the third of
                // the three sites. `{% firstof p|safe|linebreaks %}` gets the
                // same answer the `{{ … }}` arms do, or this is #1646 again.
                filters::InputSafety {
                    container: runtime_safe,
                    items: items_safe,
                },
                context.autoescape(),
                if replay { literal_value.as_mut() } else { None },
                if replay { blank_value.as_mut() } else { None },
            )?;
            if !replay
                && literal_value
                    .as_ref()
                    .is_some_and(|(literal, _)| !literal.to_string().is_empty())
                && new_value.to_string() != value.to_string()
            {
                literal_value = None;
                blank_value = None;
                literal_blocked = true;
            }
            value = new_value;
            // Captured before the reassignment — see the Variable arm (#2283).
            let input_was_safe = runtime_safe;
            // This arm always had LAST-filter semantics and its comment
            // claimed the other two matched it. They did not, until #2259
            // extracted `filter_output_is_safe` and pointed all three at it.
            runtime_safe = filter_output_is_safe(filter_name, produced_safe, input_was_safe);
            items_safe = filter_output_items_are_safe(filter_name, items_safe, input_was_safe);
        }

        context.take_provenance_flatten();
        if capture.is_some() {
            context.restore_provenance_literals(vec![LiteralOutput {
                html: if literal_blocked {
                    Some(String::new())
                } else {
                    literal_value.map(|(value, _)| value.to_string())
                },
                blank_html: if literal_blocked {
                    Some(String::new())
                } else {
                    blank_value.map(|(value, _)| value.to_string())
                },
                blank_openings: Vec::new(),
                openings: Vec::new(),
                blocked: literal_blocked,
            }]);
        }
        return Ok((value, runtime_safe));
    }

    // Try to get from context
    if let Some(value) = context.get(expr) {
        // The context's own `mark_safe` flag, NOT a hard `false` (#2274). The
        // pipe branch above seeds `runtime_safe` from exactly this, so leaving
        // this arm at `false` would mean `{% firstof v %}` escapes while
        // `{% firstof v|lower %}` — one identity filter later — does not.
        // Django's `render_value_in_context` runs `conditional_escape`, which
        // honours `SafeData` with or without a filter.
        return Ok((value.clone(), context.is_safe(expr)));
    }

    // Django's `True` / `False` / `None` have NO arm here, deliberately (#2347).
    //
    // They used to: this function spelled them inline while `Context::resolve`
    // — the resolver `{{ }}` output and the filter-argument channels use — had
    // no arm at all, which is why `{% if True %}` was right and `{{ True }}`
    // rendered the empty string. Same three names, two resolvers, one of them
    // wrong: #1646.
    //
    // The fix put them in `Context::resolve`, and this function ALREADY ends
    // with a `context.resolve(expr)` fallback — so an arm here would be a
    // second mechanism shadowing the first. It was measured as exactly that:
    // with the arm present, gating it off reddened only a source-grep pin,
    // because every behavioural case still resolved through the fallback
    // (#2129/#2135). Deleted rather than tested around (#2233), which leaves
    // one statement of the rule and makes the `{% if %}` / `{% with %}` /
    // `{% firstof %}` operands and `{{ }}` answer from the same place by
    // construction rather than by agreement.
    //
    // Precedence is unchanged and is Django's: `context.get` above wins,
    // because `builtins` is `Context.dicts[0]` and `__getitem__` walks
    // `reversed(self.dicts)`, so a user variable named `True` shadows it.
    //
    // The LOWERCASE spellings below are a djust extension rather than Django
    // parity — `{% if true %}` is an undefined variable to Django and answers
    // False — so they stay HERE, in the tag-operand resolver where they have
    // always been, and are deliberately absent from `template_builtin`, which
    // is exactly the Django set. `Value::None` for `none`, not `Missing`: the
    // two are distinct (#2203) and this spelling denotes the singleton.
    match expr {
        "true" => return Ok((Value::Bool(true), false)),
        "false" => return Ok((Value::Bool(false), false)),
        "none" => return Ok((Value::None, false)),
        _ => {}
    }

    // The numeric and quoted literals, through the ONE helper that recognizes
    // them (#2376). This arm used to spell them inline — an `i64` parse, an
    // `f64` parse, and a quote-strip that reported `false` for safety — while
    // `Node::Variable` had no literal arm AT ALL. Two resolvers, one of them
    // blind: `{% if "<b>" %}` was right and `{{ "<b>" }}` rendered the EMPTY
    // STRING. Exactly #2347's shape, three literal kinds over.
    if let Some(literal) = django_literal(expr) {
        return Ok(literal);
    }

    // Last resort: the getattr walk over raw Python objects that
    // `Context::resolve` adds on top of `Context::get` (#806). The `{{ }}`
    // arm has always used it, so without this arm `{% for x in user.orders %}`
    // resolved a DB relation and `{% for x in user.orders|slice:":5" %}` — the
    // same expression through this function, since #2325 routes the tag here —
    // would not. Placed AFTER the literal arms so nothing that resolves today
    // changes, and so the GIL round-trip it costs is paid only on a genuine
    // miss rather than on every `{% if a == 5 %}` operand.
    if let Some(value) = context.resolve(expr)? {
        let safe = value.is_safe_string() || context.is_safe(expr);
        return Ok((value, safe));
    }

    Ok((Value::Missing, false))
}

/// Does this pair involve an EXACT-DIGIT numeric — `Decimal` or `BigInt`?
/// (#2214, #2260)
///
/// Guards the equality widening so it cannot reach `(Float, Integer)`, which
/// has its own arms — `_ => false` when this guard was written, exact since
/// #2243, and an epsilon in neither case. Ordering (`<`, `>`) needs no such
/// guard: `try_compare` already carried explicit `(Float, Integer)` and
/// `(Integer, Float)` arms before this change, and every remaining combination
/// `numeric_pair` admits involves one of the two exact-digit variants, which
/// have no arms of their own — so nothing without one reaches its wildcard.
fn is_decimal_pair(a: &Value, b: &Value) -> bool {
    // `BigInt` too (#2260): it is the other exact-digit numeric variant, it has
    // no arm of its own here either, and the reason is the same one — before
    // the variant it was a `Float` and reached the `(Float, Integer)` arms.
    let wide = |v: &Value| matches!(v, Value::Decimal(_) | Value::BigInt(_));
    wide(a) || wide(b)
}

/// Both operands as f64, but ONLY when both are genuinely numeric (#2214).
///
/// Deliberately narrower than `ToF64`, which also parses strings: widening `==`
/// and `<`/`>` to strings would make `{% if "5" == 5 %}` true, where Django
/// says false. This exists so a Decimal compares against an Integer or a Float
/// — which it did before the variant, when it was a Float — without opening
/// that door.
fn numeric_pair(a: &Value, b: &Value) -> Option<(f64, f64)> {
    // `BigInt` is admitted for the same reason `Decimal` is, and NOT admitting
    // it was a real regression the #2260 differential caught: a Python int past
    // `i64` used to arrive as a `Float` and take the `(Float, Integer)` arm, so
    // `{% if p > 10 %}` answered `gt`. As a `BigInt` with no arm it fell to this
    // wildcard, got `None`, and the ordering came back 0 — "equal", so BOTH
    // `>` and `<` were false and the template silently took the wrong branch.
    // Exactly the #2244 hole, one variant over.
    let numeric = |v: &Value| {
        matches!(
            v,
            Value::Integer(_) | Value::Float(_) | Value::Decimal(_) | Value::BigInt(_)
        )
    };
    if numeric(a) && numeric(b) {
        Some((a.as_f64()?, b.as_f64()?))
    } else {
        None
    }
}

/// `i64 == f64` with Python's exact semantics (#2243).
///
/// The obvious spelling is `a as f64 == b`, and it is wrong above 2^53, where
/// the cast rounds: `9007199254740993 as f64` IS `9007199254740992.0`, so the
/// comparison answers true for two values Python calls different. Python
/// compares an int to a float without converting either — an int equals a float
/// only when the float is a whole number naming that same integer — so this
/// goes the other way and converts the FLOAT, which is always exact when it
/// succeeds.
///
/// A non-finite or fractional float can equal no integer; neither can a whole
/// float outside `i64`'s range, which is the only case the range guard exists
/// for (`b as i64` saturates rather than wrapping, so without it `1e300` would
/// compare equal to `i64::MAX`).
fn int_eq_float(a: i64, b: f64) -> bool {
    if !b.is_finite() || b.fract() != 0.0 {
        return false;
    }
    // -2^63 exactly; its negation is 2^63, one past `i64::MAX`. Both are exact
    // in f64, so the bounds are precise rather than approximate.
    let min = i64::MIN as f64;
    if b < min || b >= -min {
        return false;
    }
    b as i64 == a
}

/// A bool as the integer Python says it is, or `None` for anything else (#2244).
///
/// `bool` subclasses `int` in Python: `True` IS `1` numerically, so `True == 1`,
/// `False == 0`, `True > 0` and `True == Decimal('1')` are all true and Django
/// says so. Substituting the integer — rather than adding a pairwise arm per
/// numeric type — is exactly what Python does, and it routes a bool through the
/// SAME arm its integer value takes, so the two can never drift (#1646).
///
/// The two traps `int_eq_float` documents do not bite here, and it is worth
/// saying why rather than inheriting its guards blind: a bool is only ever 0 or
/// 1, so there is no float residue near it to mistake for zero and nothing
/// anywhere near 2^53 to round. The substitution inherits the exact comparison
/// regardless, by going THROUGH the Integer arms rather than around them.
fn bool_as_int(v: &Value) -> Option<Value> {
    match v {
        Value::Bool(b) => Some(Value::Integer(i64::from(*b))),
        _ => None,
    }
}

fn values_equal(a: &Value, b: &Value) -> bool {
    // A bool against a NON-bool is compared as the integer it is (#2244).
    //
    // Bool-vs-bool is excluded because it has its own arm below with the same
    // answer — excluding it keeps that arm live rather than dead, and bounds
    // this at one substitution per side (after either, that operand is an
    // `Integer` and cannot match again).
    match (bool_as_int(a), bool_as_int(b)) {
        (Some(_), Some(_)) | (None, None) => {}
        (Some(a), None) => return values_equal(&a, b),
        (None, Some(b)) => return values_equal(a, &b),
    }
    // A QuerySet's row is a map of the fields the template reads. Against another row or a
    // model of the context it is the same row or not, whatever each side carries (#4502).
    if let Some(same) = a.is_same_model(b, values_equal) {
        return same;
    }
    match (a, b) {
        // BOTH variants, same as `values_identity` below (#2203 review). The
        // `None` literal resolves to `Value::None` and Python None converts to
        // it, so an arm matching only `Missing` made `{% if x == None %}`
        // unconditionally FALSE — a regression against Django and against the
        // previous release. `values_identity` got this arm and `values_equal`,
        // nineteen lines above it in the same file, did not: #1646 drift
        // between two functions one commit touched.
        (Value::Missing | Value::None, Value::Missing | Value::None) => true,
        (Value::Bool(a), Value::Bool(b)) => a == b,
        (Value::Integer(a), Value::Integer(b)) => a == b,
        (Value::Float(a), Value::Float(b)) => floats_equal(*a, *b),
        // Mixed int/float, EXACTLY — `{% if x == 0 %}` on `0.0` (#2243).
        //
        // `try_compare` has carried `(Integer, Float)` and `(Float, Integer)`
        // arms all along, so `{% if x > 0 %}` was right for a float while
        // `{% if x == 0 %}` fell to `_ => false` and was unconditionally wrong.
        // Django says true, because Python does.
        //
        // NOT the epsilon those ordering arms use, and not the one two lines
        // above: an absolute tolerance here answers true for `0.1 + 0.2 - 0.3`
        // (`5.55e-17`), a float residue silently taking the wrong branch. That
        // shipped briefly in #2240 and was reverted as a worse bug than this
        // one. `(Float, Float)` keeps its epsilon — a separate question (#1079).
        (Value::Integer(a), Value::Float(b)) => int_eq_float(*a, *b),
        (Value::Float(a), Value::Integer(b)) => int_eq_float(*b, *a),
        (
            Value::String(a) | Value::SafeString(a) | Value::ModelName(a, _),
            Value::String(b) | Value::SafeString(b) | Value::ModelName(b, _),
        ) => a == b,
        // Two sequences of the SAME kind: same length, pairwise equal (#2335).
        // Without this arm two lists fell to `_ => false` and were never equal
        // — not even to themselves — so `{% if a == b %}` silently took the
        // `{% else %}` branch, the direction that HIDES content.
        //
        // Recursion, not element-wise `==`, is what carries the numeric
        // widening down: `[1] == [1.0]` and `[True] == [1]` are both true in
        // Python, and both go through the same `bool_as_int` / `int_eq_float`
        // arms above rather than a second copy of those rules (#1646).
        //
        // List-against-Tuple is deliberately NOT matched. Python's `[1] ==
        // (1,)` is **False**, so a "both are sequences" arm would be wrong in
        // the one direction a curated test is least likely to cover; the
        // randomised differential in
        // `test_dict_iteration_and_sequence_equality_2334_2335.py` samples the
        // cross-type case explicitly.
        (Value::List(a), Value::List(b))
        | (
            Value::Tuple(a) | Value::NamedTuple { items: a, .. },
            Value::Tuple(b) | Value::NamedTuple { items: b, .. },
        ) => a.len() == b.len() && a.iter().zip(b.iter()).all(|(x, y)| values_equal(x, y)),
        // Python compares dicts by key/value pairs, ORDER-INDEPENDENTLY:
        // `{"a": 1, "b": 2} == {"b": 2, "a": 1}` is true. `IndexMap`'s own
        // `PartialEq` agrees, but is spelled out here so the element
        // comparison recurses through `values_equal` (numeric widening again)
        // rather than through `Value`'s — which it does not derive.
        (Value::Object(a), Value::Object(b)) => {
            a.len() == b.len()
                && a.iter()
                    .all(|(k, v)| b.get(k).is_some_and(|other| values_equal(v, other)))
        }
        // #2899: a carried mapping against a plain map — `OrderedDict(a=1) ==
        // {"a": 1}` is True in Python, so it is here.
        (Value::Encoded(e), other @ Value::Object(_))
        | (other @ Value::Object(_), Value::Encoded(e))
            if e.eq_class == Some(EqClass::Mapping) =>
        {
            // Python's own `==` against the plain map rebuilt as a `dict`: a
            // `QueryDict` compares its LIST storage, an `OrderedDict` ignores
            // order against a plain dict — whatever the object's `__eq__` says.
            e.live_eq_value(other).unwrap_or(false)
        }
        // Two members of the datetime family (#2471). Without this arm two
        // `Encoded`s fell to `_ => false` and were never equal — not even to
        // themselves — so `{% if a == b %}` on a datetime against ITSELF took
        // the `{% else %}` branch, the direction that HIDES content. The exact
        // shape #2335 fixed for lists, one variant later; `Value::Encoded`
        // arrived in #2448 and got neither this arm nor `try_compare`'s.
        //
        // Through `encoded_equal`, which reaches the ordering for every class
        // that HAS one — so equality is `Some(Equal)` and not a second rule
        // that could drift from the ordering one, the failure #2244/#2243/#2335
        // each had. A pair Python refuses (a `date` against a `datetime`, a
        // naive against an aware, a `set` against a `complex`) answers `None`
        // there and so stays `false` here, which is what Django answers and
        // what this wildcard already answered before the arm existed.
        (Value::Encoded(a), Value::Encoded(b)) => encoded_equal(a, b),
        // A UUID read off a model row is its text (the floor hands out no UUID
        // object, and neither does a LiveView's state), while one in the context
        // is a UUID: `{% if row.ref == ref %}` compares the two spellings. Python
        // says a `UUID` never equals a `str`; that cannot be told apart here.
        (Value::Encoded(e), Value::String(s)) | (Value::String(s), Value::Encoded(e)) => {
            uuid_text(e) == Some(s.as_str())
        }
        // An opaque NUMBER against a real one (#2480). `complex(0) == 0` is
        // True in Python and Django, and no `(Encoded, Encoded)` arm reaches
        // it. A `Bool` has already become an `Integer` at the top of this
        // function, so `{% if p == True %}` on a `complex(1)` lands here too.
        //
        // Deliberately NOT extended to `Decimal` or `BigInt`: both are exact
        // types whose Python comparison against a `complex` is exact as well,
        // and an `f64` cannot answer it. Those cells stay open and are pinned
        // as declined rather than answered approximately.
        (Value::Encoded(e), Value::Integer(i)) | (Value::Integer(i), Value::Encoded(e)) => {
            encoded_equals_integer(e, *i)
        }
        (Value::Encoded(e), Value::Float(f)) | (Value::Float(f), Value::Encoded(e)) => {
            matches!(e.eq_class, Some(EqClass::Number { real, imag }) if imag == 0.0 && real == *f)
        }
        // Pairs involving a DECIMAL, and only those. Without this
        // `{% if p == 19.99 %}` went false the moment a Decimal stopped being a
        // Float (#2214).
        //
        // The `is_decimal_pair` restriction is load-bearing and was missing.
        // `numeric_pair` alone also catches `(Float, Integer)` — no Decimal in
        // sight — which on the previous release fell to `_ => false` and now
        // took an absolute `f64::EPSILON` tolerance. That silently changed
        // `{% if delta == 0 %}` for ordinary float residues: `0.1 + 0.2 - 0.3`
        // is `5.55e-17`, which Django calls non-zero and this called zero.
        //
        // A scope leak, not a design choice — the comment here even said "every
        // pair involving a Decimal" while the code did more, which is how it
        // survived review twice (#1079, #1867).
        _ if is_decimal_pair(a, b) => match numeric_pair(a, b) {
            Some((a, b)) => floats_equal(a, b),
            None => false,
        },
        // Everything else keeps the pre-#2214 answer. A guarded arm is not
        // exhaustive, so this arm is still reachable — but no longer for
        // `(Float, Integer)`, which has had its own exact arms since #2243.
        _ => false,
    }
}

/// Python's ordering for two [`Encoded`]s, or `None` where Python refuses
/// (#2480).
///
/// **The ONE reader of `Encoded::python_partial_cmp`**, and the one place the
/// `Encoded` half of `==` / `<` / `<=` / `>` / `>=` is decided. Its three
/// callers — [`values_equal`] (through [`encoded_equal`]), [`try_compare`] and
/// `filters::compare_sort_values` — reach every class through here, so an
/// operator cannot drift from its neighbours (#1646). That is the same
/// property `python_partial_cmp` had before this wrapper existed; the wrapper
/// exists because the [`EqClass::Set`] order compares carried ITEMS with
/// Django's `==`, which is [`values_equal`] — a function `djust_core` does not
/// have and deliberately will not grow (`Value` has no `PartialEq`).
///
/// # The classes that order, and the ones that must not
///
/// | class | `==` | `<` `<=` `>` `>=` |
/// |---|---|---|
/// | `EqClass::Set` | items, both ways | SUBSET, a real partial order |
/// | `EqClass::Number` | components | **never** — `complex(0) < complex(0)` RAISES |
/// | `EqClass::Identity` | the repr token | **never** — `object() < object()` RAISES |
/// | `None` (the datetime family) | `cmp_key` | `cmp_key` |
///
/// So the Number and Identity classes answer `None` HERE and are answered by
/// [`encoded_equal`] instead. Giving them a key to reach equality — the
/// obvious one-line version of this fix — would turn
/// `{% if p <= q %}` on a `complex(0)` from Django's `N` into `Y`, trading
/// eight closed cells for a new divergence.
///
/// A cross-class pair is `None`, which is right: `set() < complex(0)` raises
/// in Python and `set() == complex(0)` is False.
pub(crate) fn encoded_partial_cmp(a: &Encoded, b: &Encoded) -> Option<std::cmp::Ordering> {
    match (a.eq_class, b.eq_class) {
        (Some(EqClass::Set), Some(EqClass::Set)) => set_partial_cmp(a, b),
        // Either side carrying a class that does not order — including a Set
        // against a datetime — answers `None`, the pre-#2480 answer.
        (Some(_), _) | (_, Some(_)) => None,
        // The datetime family, unchanged: `Encoded::python_partial_cmp` is
        // still the whole of it.
        (None, None) => a.python_partial_cmp(b),
    }
}

/// The text of a carried `uuid.UUID`, which is what it is equal by.
fn uuid_text(e: &Encoded) -> Option<&str> {
    (e.type_name == "UUID").then(|| e.display.text())
}

/// Python's `==` for two [`Encoded`]s (#2480).
///
/// Equality goes through [`encoded_partial_cmp`] for every class that HAS an
/// ordering, so those two can never disagree; the two equality-only classes
/// are the arms here, and they are the reason this is a separate function
/// rather than a `== Some(Equal)` at the call site.
fn encoded_equal(a: &Encoded, b: &Encoded) -> bool {
    if let (Some(a), Some(b)) = (uuid_text(a), uuid_text(b)) {
        return a == b;
    }
    match (a.eq_class, b.eq_class) {
        // Two numbers: the components, exactly. `f64`'s own `==` is Python's
        // — `0.0 == -0.0` is true on both, and a NaN component is equal to
        // nothing, which is also Python's answer.
        (
            Some(EqClass::Number { real: ra, imag: ia }),
            Some(EqClass::Number { real: rb, imag: ib }),
        ) => ra == rb && ia == ib,
        // Two identity-semantics objects: the default `repr` carries the
        // address, so the token IS the identity. See `Encoded::eq_class` for
        // the address-reuse caveat and why it cannot bite within one render.
        (Some(EqClass::Identity), Some(EqClass::Identity)) => a.repr == b.repr,
        // #2899: two carried mappings compare by items, as `dict.__eq__`
        // does; without a live handle (a round trip) by `repr`.
        (Some(EqClass::Mapping), Some(EqClass::Mapping)) => {
            a.live_eq(b).unwrap_or_else(|| a.repr == b.repr)
        }
        // #3888: two raw models, carried as floored handles: the model's own `==` (class and
        // primary key). No handle (a round trip) is "not equal", never "equal by repr": two
        // distinct rows can print the same `__str__`.
        (Some(EqClass::Live), Some(EqClass::Live)) => a.live_eq(b).unwrap_or(false),
        // Everything else — two Sets, two datetimes, and every CROSS-class
        // pair (which answers `None` there, i.e. false, exactly as Python
        // says `set() != complex(0)`).
        _ => encoded_partial_cmp(a, b) == Some(std::cmp::Ordering::Equal),
    }
}

/// The most items either side may carry before [`set_partial_cmp`] DECLINES.
///
/// Containment without a hash is quadratic, and a `set` states its own length
/// so `opaque_value` enumerates it in full however large it is — a template
/// comparing two 100k-element sets would otherwise do 10^10 [`values_equal`]
/// calls inside a render. Past this the answer is `None`: the pre-#2480
/// behaviour (never equal, never ordered), which is a cell left open rather
/// than a wrong answer.
///
/// A hash-based version is not available here: the items are [`Value`]s, whose
/// equality is [`values_equal`] — which equates `1` with `1.0` and so is not a
/// hash-compatible relation without a canonicalisation this fix does not need.
const SET_COMPARE_CAP: usize = 1_000;

/// Python's `set` ordering — CONTAINMENT, which is partial (#2480).
///
/// `collections.abc.Set` defines `__le__` as "every element of self is in
/// other" and `__eq__` as `len(self) == len(other) and self <= other`, so both
/// directions of containment answer all five operators at once:
///
/// ```text
/// a ⊆ b and b ⊆ a  ->  Equal      {'a'} == {'a'},  set() == frozenset()
/// a ⊆ b only       ->  Less       set() < {'a'}
/// b ⊆ a only       ->  Greater
/// neither          ->  None       {1} vs {2}: all four operators False
/// ```
///
/// `None` for the incomparable case is exactly Python's answer, and is why the
/// partial order can live in an `Option<Ordering>` at all — every caller
/// already renders `None` as "false for all four ordering operators", which is
/// what `{% if {1} < {2} %}` must do.
///
/// Element equality is [`values_equal`] and not a structural compare, because
/// Python's is: `{1} == {1.0}` is True.
fn set_partial_cmp(a: &Encoded, b: &Encoded) -> Option<std::cmp::Ordering> {
    // A Set is iterable by construction, so `items` is `Some` for every value
    // this crate builds. It can be `None` for one restored from a wire width
    // that predates the field — which also predates `eq_class`, so this is
    // unreachable today and is a decline rather than a panic.
    let (Some(a_items), Some(b_items)) = (&a.items, &b.items) else {
        return None;
    };
    if a_items.len() > SET_COMPARE_CAP || b_items.len() > SET_COMPARE_CAP {
        return None;
    }
    let contains = |hay: &[Value], needle: &Value| hay.iter().any(|x| values_equal(x, needle));
    let a_in_b = a_items.iter().all(|x| contains(b_items, x));
    let b_in_a = b_items.iter().all(|x| contains(a_items, x));
    match (a_in_b, b_in_a) {
        (true, true) => Some(std::cmp::Ordering::Equal),
        (true, false) => Some(std::cmp::Ordering::Less),
        (false, true) => Some(std::cmp::Ordering::Greater),
        (false, false) => None,
    }
}

/// Does this opaque NUMBER equal a Python `int`? (#2480)
///
/// EXACTLY, which is what Python does: `complex(2**53) == 2**53 + 1` is
/// **False** even though `float(2**53 + 1)` rounds to the value the complex
/// holds. So the comparison runs in the integer domain — the carried `f64` is
/// converted back to an `i64` and must round-trip — rather than casting the
/// `i64` to an `f64`, which would answer True for that pair.
fn encoded_equals_integer(e: &Encoded, i: i64) -> bool {
    let Some(EqClass::Number { real, imag }) = e.eq_class else {
        return false;
    };
    // Through [`int_eq_float`] rather than a second spelling of it. That
    // function already IS "Python's exact int-against-float", including the two
    // traps a hand-rolled version gets wrong — the `2**53 + 1` rounding and the
    // saturating `as i64` at `1e300` — and a belt-and-braces copy beside it is
    // one fix plus one decoration that no test can separate (v1.1.1-2 rule 3).
    imag == 0.0 && int_eq_float(i, real)
}

/// Django identity comparison for the `is` / `is not` template operators.
///
/// Mirrors Python's `is`: identity holds only for the singletons
/// `None`, `True`, and `False`. Arbitrary equal values (`5 is 5`,
/// `"a" is "a"`) are NOT contractually identical — CPython interning is
/// an implementation detail templates must not rely on — so non-singleton
/// types always return false. This is intentionally stricter than
/// [`values_equal`].
fn values_identity(a: &Value, b: &Value) -> bool {
    match (a, b) {
        // `Missing` and `None` are DIFFERENT values (#2203) but both satisfy
        // `is None`. Django reaches the same place from the other side: an
        // absent variable resolves to `None` in its expression machinery, so
        // `{% if absent is None %}` is true there too. Keeping them distinct
        // for RENDERING while equating them for `is None` is what preserves
        // both behaviours.
        (Value::Missing | Value::None, Value::Missing | Value::None) => true,
        (Value::Bool(a), Value::Bool(b)) => a == b,
        // Non-singletons: Python `is` is not identity-stable; treat as false.
        _ => false,
    }
}

/// Order two floats as Python does — the ONE place that decides it (#2349).
///
/// Four arms of [`try_compare`] used to spell
/// `if (a - b).abs() < f64::EPSILON { 0 } else if a < b { -1 } else { 1 }`
/// inline, and that idiom is **undefined for a non-finite operand**:
/// `(inf - inf)` is NaN and every comparison against NaN is false, so the
/// tolerance answered "not equal" and the chain fell through its `else` to
/// "greater". Every NaN pair therefore answered TRUE for `>` and `>=`, where
/// Python answers False for all four operators — 22 of #2349's 26 divergent
/// cells.
///
/// # `is_nan`, NOT `!is_finite`
///
/// A NaN is not the same thing as a pair Python refuses to order. `"a" >= 1`
/// RAISES `TypeError`, which Django catches and resolves False — that is
/// #2338, and [`try_compare`] answers `None` for it. `float("nan") >= float("nan")`
/// raises nothing: it evaluates, and returns False. Different mechanism, same
/// vehicle — `None` means "all four operators are false", which is exactly
/// Python's answer for a NaN.
///
/// `±inf` orders NORMALLY in Python (`-inf < 1 < inf` are all True), so the
/// guard is `is_nan` and not `!is_finite`. Getting that wrong would trade 22
/// divergent cells for a different set.
///
/// # Why exact `==` comes before the epsilon
///
/// `inf == inf` is True in Python and the epsilon cannot say so. The exact
/// check is a no-op for a finite pair — `a == b` implies `|a - b| == 0`, which
/// the epsilon already calls equal — so it changes nothing except the case the
/// epsilon is undefined for.
///
/// Whether the epsilon should exist for FINITE floats at all is an older and
/// separate question (#2243 documents it as deliberately out of scope), and it
/// stays out of scope here: this function keeps that behaviour byte for byte
/// for any pair of finite floats.
fn order_floats(a: f64, b: f64) -> Option<i32> {
    if a.is_nan() || b.is_nan() {
        return None;
    }
    if a == b {
        return Some(0);
    }
    // The tolerance, unguarded — and that is a decision, not an oversight.
    //
    // A first version wrote `a.is_finite() && b.is_finite() && …` here. The
    // gate-off then found the guard SURVIVED its own mutation, which is a
    // question rather than a pass (#2129/#2135 + the v1.1.1-2 rule): it turned
    // out to be a provable semantic no-op, so it was deleted rather than
    // tested around (#2233).
    //
    // The proof: control only reaches this line when neither operand is NaN
    // AND `a != b`. If either is `±inf` then `a - b` cannot be NaN — that
    // needs `inf - inf` with the SAME sign, which `a != b` excludes — so it is
    // `±inf`, and `inf < f64::EPSILON` is false. The tolerance therefore
    // cannot fire for a non-finite pair whatever it is written as, and the
    // guard only implied a hazard that does not exist.
    if (a - b).abs() < f64::EPSILON {
        return Some(0);
    }
    Some(if a < b { -1 } else { 1 })
}

/// Are two floats equal as Python has it — the ONE place that decides it
/// (#2349).
///
/// [`values_equal`]'s `(Float, Float)` arm and its `is_decimal_pair` wildcard
/// both spelled the epsilon inline, and `inf == inf` came out **False** where
/// Django and Python say True: `(inf - inf)` is NaN, so the tolerance test is
/// false. `{% if x == y %}` on two infinities silently took the `{% else %}`
/// branch, and `float("inf")` is an ordinary value a view can hold.
///
/// The NaN answer was right only BY ACCIDENT. `nan == nan` is False in Python,
/// and the epsilon produced False for the same undefined-comparison reason that
/// made `inf` wrong — so a future change to the tolerance would have flipped it
/// silently with no test failing. The branch below makes the right answer
/// intentional: for a non-finite operand, IEEE `==` IS Python's answer —
/// `nan == nan` false, `inf == inf` true, `inf == 1.0` false, `inf == -inf`
/// false.
///
/// The epsilon for finite floats is untouched and out of scope (#2243).
fn floats_equal(a: f64, b: f64) -> bool {
    if !a.is_finite() || !b.is_finite() {
        return a == b;
    }
    (a - b).abs() < f64::EPSILON
}

/// Order two values as Python does: `Some(-1 | 0 | 1)`, or **`None` when
/// Python cannot order them at all** (#2338).
///
/// The `None` is the whole point, and returning an `i32` with 0 standing in for
/// it is the bug this replaced. 0 reproduced Django exactly for `>` and `<` —
/// Python raises `TypeError`, Django's `{% if %}` catches it and answers False,
/// and 0 makes both of those false — but `>=` and `<=` read the same 0 as
/// "equal" and answered **True** for every pair with no ordering arm: a string
/// against an int, a list against a tuple, a dict against anything, two
/// `None`s. Silent, and permissive: `{% if x >= threshold %}` opened its gate
/// on operands that cannot be compared.
///
/// So there is deliberately NO `compare_values(a, b) -> i32` wrapper left. One
/// existed briefly in #2335 and was removed before merge precisely because,
/// with every caller reading only the `i32`, the `Option` was observationally
/// equivalent to 0 — a second mechanism shadowing the first. The `Option` is
/// only worth having if the operators consume it, so all four do
/// (`is_some_and`) and nothing else may re-collapse it.
fn try_compare(a: &Value, b: &Value) -> Option<i32> {
    // Ordering has the same hole `values_equal` had, from the other side
    // (#2244): there is no `Bool` arm here at all, so `{% if flag > 0 %}` fell
    // to `numeric_pair`, which admits only the numeric variants, returned
    // `None`, and yielded 0 — "equal", so BOTH `>` and `<` were false while
    // `>=` and `<=` were both true. Django says `True > 0`.
    //
    // #2260 hit exactly this again with `BigInt`, which was likewise not on
    // that admitted list: the hole is a per-variant one, and it reopens for
    // every variant added without a decision here.
    //
    // Unlike `values_equal` there is no bool-vs-bool arm to defer to, so this
    // covers that pair too: `{% if a > b %}` on `True`/`False` was 0/"equal"
    // and is now 1, which is what Django answers.
    match (bool_as_int(a), bool_as_int(b)) {
        (None, None) => {}
        (Some(a), Some(b)) => return try_compare(&a, &b),
        (Some(a), None) => return try_compare(&a, b),
        (None, Some(b)) => return try_compare(a, &b),
    }
    match (a, b) {
        (Value::Integer(a), Value::Integer(b)) => Some(a.cmp(b) as i32),
        (Value::Float(a), Value::Float(b)) => order_floats(*a, *b),
        // Allow comparing integers and floats
        (Value::Integer(a), Value::Float(b)) => order_floats(*a as f64, *b),
        (Value::Float(a), Value::Integer(b)) => order_floats(*a, *b as f64),
        (
            Value::String(a) | Value::SafeString(a) | Value::ModelName(a, _),
            Value::String(b) | Value::SafeString(b) | Value::ModelName(b, _),
        ) => Some(a.cmp(b) as i32),
        // Lexicographic, as Python orders two sequences of the same kind
        // (#2335): the first differing element decides, and if one is a prefix
        // of the other the shorter is smaller. The mirror of the `values_equal`
        // arm above, and it must stay in step with it — the two answered
        // differently for a list on the previous release, which is the shape
        // #2244 and #2243 both had.
        //
        // Cross-kind (list vs tuple) and `Object` are deliberately absent:
        // Python RAISES `TypeError` for both, so they fall to the wildcard and
        // come back `None` — false for all four of `<`, `>`, `<=`, `>=`, which
        // is what Django answers.
        //
        // Python's own algorithm, not an approximation of it: it walks with
        // `==`, and ONLY AN EQUAL PAIR CONTINUES the walk. That one rule
        // carries both halves.
        //
        // `[{}, 1] < [{}, 2]` is True in Python even though two dicts cannot
        // be ORDERED — they never need to be, because they are equal, so the
        // walk moves on. And an unequal pair DECIDES the comparison, whatever
        // it answers — including the `None` an incomparable pair yields, which
        // propagates out of the WHOLE comparison rather than being read as a
        // tie. `[[], 'a', ('b',)] >= [1]` is False in Python for the same
        // reason `>` is: the first pair raises, and the length never enters it.
        //
        // The first draft asked for an ordering FIRST and continued whenever
        // it answered 0 — which conflates "equal" with "incomparable" and
        // falls through to the length tie-break, so
        // `[[], 'a', ('b',)] > [1]` answered True (3 elements beats 1) where
        // Django answers False. The randomised differential caught it in 27 of
        // 28,500 cells; no curated case here had the shape. Returning `None`
        // rather than 0 is what keeps that closed on the `>=` / `<=` side too,
        // where a 0 would have re-opened it as "equal" (#2338).
        (Value::List(a), Value::List(b))
        | (
            Value::Tuple(a) | Value::NamedTuple { items: a, .. },
            Value::Tuple(b) | Value::NamedTuple { items: b, .. },
        ) => {
            for (x, y) in a.iter().zip(b.iter()) {
                if values_equal(x, y) {
                    continue;
                }
                return try_compare(x, y);
            }
            Some(a.len().cmp(&b.len()) as i32)
        }
        // Two members of the datetime family (#2471). The mirror of
        // `values_equal`'s arm and the SAME call, so the two cannot answer
        // differently — the drift #2244, #2243 and #2335 each shipped once.
        //
        // Without it `{% if a < b %}` on two `timedelta`s fell to
        // `numeric_pair`, which admits no `Encoded`, and answered `None` — so
        // `<` and `>` were both false and the template silently took the wrong
        // branch. A pair Python cannot order stays `None`, which is Django's
        // own answer (`smart_if` swallows the `TypeError` to False).
        (Value::Encoded(a), Value::Encoded(b)) => encoded_partial_cmp(a, b).map(|ord| ord as i32),
        // No `(Missing, Missing) => 0` arm, and its absence is deliberate
        // (#2338): Python's `None < None` RAISES, so Django answers False for
        // all four operators, and the 0 this used to return made `>=` and `<=`
        // both true. `{% if a >= b %}` over two variables the context does not
        // define now answers False, as Django does. `==` is unaffected — it
        // goes through `values_equal`, where `Missing`/`None` ARE equal,
        // matching Django's `ignore_failures` resolution of an absent variable
        // to `None`.
        //
        // Any remaining numeric pair — which is every pair involving a Decimal
        // or a BigInt (#2214, #2260). This is the `{% if p > 10 %}` case:
        // without it the fallthrough is `None`, `>` and `<` both fail, and the
        // template silently takes the wrong branch. It is the second of the two
        // regressions measured against serializing a Decimal as a plain string.
        _ => match numeric_pair(a, b) {
            Some((a, b)) => order_floats(a, b),
            // Python cannot order this pair: `None`, so every operator is false.
            None => None,
        },
    }
}

/// `{% firstof %}`'s value — the first truthy operand, already escaped.
///
/// `None` means every operand was falsy, which renders as the empty string and
/// assigns the empty string. Extracted from the render arm so the `as <var>`
/// form computes it exactly once, from one definition, rather than the arm and
/// the assignment growing their own copies (CLAUDE.md #1646).
///
/// Uses `get_value_safe` for dotted-path support (e.g. `user.name`) AND to
/// thread the runtime-safe flag (#1672): a custom filter that `mark_safe()`s
/// at runtime (e.g. `{% firstof a|md %}`) must NOT be re-escaped, matching the
/// `Variable` / `InlineIf` arms (#1660). `runtime_safe` is true ONLY when the
/// LAST filter produced a genuine `SafeString` → fail-safe.
fn first_of(
    args: &[String],
    context: &Context,
) -> Result<(Option<Value>, bool, Option<LiteralOutput>)> {
    for arg in args {
        let (val, runtime_safe) = get_value_safe_ignoring_failures(arg.trim(), context)?;
        let capture = captured_expression(arg.trim(), context);
        if val.is_truthy() {
            let safe = runtime_safe || val.string_conversion_is_safe();
            let text = val.to_string();
            return Ok((
                Some(if context.autoescape() {
                    Value::SafeString(if safe {
                        text
                    } else {
                        filters::html_escape(&text)
                    })
                } else if safe {
                    Value::SafeString(text)
                } else {
                    Value::String(text)
                }),
                expression_is_literal(arg.trim(), context),
                capture,
            ));
        }
    }
    // Django binds the initial plain empty string when no operand is truthy.
    Ok((None, true, None))
}

/// `{% widthratio %}`'s value, arm for arm with Django's `WidthRatioNode`.
///
/// Before #2355 this was `to_f64().unwrap_or(0.0)` three times over, so every
/// non-numeric operand answered `0` where Django answers the empty string —
/// 16,006 of the 17,298 cells the `widthratio` shape builds. The corpus could
/// not report it because it built no `widthratio` cell at all.
///
/// Django's order is load-bearing and reproduced here rather than tidied:
///
/// * `int(max_width)` happens FIRST, and its failure is a
///   `TemplateSyntaxError` — not the empty string. A raise is the harder
///   answer, and it is Django's.
/// * `float(value)` / `float(max_value)` failing is a `ValueError`, caught,
///   and the result is `""`. `Value::Missing` reaches that arm the same way
///   Django's does: `FilterExpression` swallows `VariableDoesNotExist` into
///   `string_if_invalid` (`""`), and `float("")` raises.
/// * a zero divisor is `"0"`, and it is checked as `== 0.0` so `-0.0` is
///   included — Python raises `ZeroDivisionError` for both.
/// * a non-finite ratio is `""`: `round(inf)` raises `OverflowError` and
///   `round(nan)` raises `ValueError`, and Django catches both.
fn width_ratio(value: &str, max_value: &str, max_width: &str, context: &Context) -> Result<String> {
    let max_w = py_int(&get_value(max_width, context)?).ok_or_else(|| {
        crate::registry::library_syntax_error("widthratio final argument must be a number")
    })?;
    let (Some(val), Some(max_val)) = (
        get_value(value, context)?.to_f64(),
        get_value(max_value, context)?.to_f64(),
    ) else {
        return Ok(String::new());
    };
    if max_val == 0.0 {
        return Ok("0".to_string());
    }
    Ok(py_round_to_string(val / max_val * max_w).unwrap_or_default())
}

/// `int(v)` for the one operand Django applies it to, or `None` for a raise.
///
/// Deliberately NOT `to_f64().map(|f| f as i64)`: Python's `int()` rejects a
/// string that merely LOOKS numeric (`int("100.6")` is a `ValueError` while
/// `float("100.6")` is fine), and that difference is the whole reason Django
/// treats this operand's failure as a syntax error rather than an empty
/// render.
///
/// Through the `int(value)` chokepoint since #2435. This was a FOURTH spelling
/// of `int()` and had drifted from the other three in two measurable ways:
/// `s.trim().parse::<i64>()` refused `"1_0"`, which Python reads as 10, and it
/// carried the result in an `i64` — so `{% widthratio 10 2 p %}` on a 31-digit
/// Python `int` rendered `46116860184273879040`, a number that appears nowhere
/// in the calculation, where Django renders `4999999999999999817948147482624`.
/// An `f64` is the honest carrier: Django's own `(value / max_value) *
/// max_width` promotes this operand to a float anyway.
///
/// Django's `except (ValueError, TypeError)` around this `int()` does not name
/// `OverflowError`, so `{% widthratio 10 2 inf %}` raises that instead of the
/// syntax error. Both engines refuse the template; only the exception's name
/// differs, and it is named here rather than modelled.
fn py_int(value: &Value) -> Option<f64> {
    crate::filters::python_int_value(value)
        .ok()
        .and_then(|digits| digits.parse::<f64>().ok())
}

/// `str(round(x))`, or `None` where Python's `round` raises.
///
/// `f64::round` is half-AWAY-FROM-ZERO and Python's `round` is
/// half-to-EVEN, so they disagree on every exact `.5`: `round(2.5)` is `2` in
/// Python and `3` in Rust. Measured, not remembered — `{% widthratio 1 2 5 %}`
/// renders `2` in Django and rendered `3` here.
///
/// The halfway correction is guarded on `|x| < 2^52` because above that a
/// double has no fractional part at all, so the branch cannot apply and
/// `x.trunc() as i64` would be a saturating cast rather than a rounding one.
/// The result is formatted with `{:.0}` on an already-integral float, which
/// prints a double's exact integer value however large — Python's `str(int)`
/// does the same, and `1e20|first`-shaped inputs really do reach here.
fn py_round_to_string(x: f64) -> Option<String> {
    if !x.is_finite() {
        return None; // OverflowError for inf, ValueError for nan — both caught.
    }
    let truncated = x.trunc();
    let rounded = if x.abs() < 4_503_599_627_370_496.0 && (x - truncated).abs() == 0.5 {
        let low = truncated;
        let high = truncated + x.signum();
        if (low as i64) % 2 == 0 {
            low
        } else {
            high
        }
    } else {
        x.round()
    };
    let text = format!("{rounded:.0}");
    // `format!("{:.0}", -0.0)` is `"-0"`; Python's `str(round(-0.4))` is `"0"`.
    Some(if text == "-0" { "0".to_string() } else { text })
}

#[cfg(test)]
mod asvar_standalone_tests {
    //! `render_node_with_loader` on an `as <var>` node emits NOTHING (#2355).
    //!
    //! Every template-reachable path routes these nodes through
    //! `sibling_updates` instead — a `{% for %}` body, an `{% if %}` branch, a
    //! `{% with %}` block and a `{% spaceless %}` block all render their
    //! children with a sibling-aware loop, so the render arm's `asvar` check
    //! never fires from a template. It is kept for the same reason
    //! `Node::AssignTag`'s standalone arm is — a direct caller of this public
    //! function has no sibling to hand a mutated context to, and the one
    //! honest answer is the empty string rather than the value Django
    //! assigns silently. These are the tests that make that arm reachable, so
    //! it is a mechanism rather than a decoration.

    use super::*;

    fn render(node: &Node, context: &Context) -> String {
        render_node_with_loader::<NoOpLoader>(node, context, None).unwrap()
    }

    #[test]
    fn recursive_partial_analysis_memoizes_shared_acyclic_graph() {
        use crate::parser::{PartialRegistry, PartialRegistryRef};
        use std::collections::HashMap;
        use std::sync::Arc;

        let registry: Arc<PartialRegistry> = Arc::new_cyclic(|weak| {
            let mut bodies = HashMap::new();
            for index in 0..40 {
                let child = || Node::PartialCall {
                    name: format!("part{}", index + 1),
                    registry: Some(PartialRegistryRef::Weak(weak.clone())),
                    site_id: None,
                };
                bodies.insert(
                    format!("part{index}"),
                    if index == 39 {
                        vec![]
                    } else {
                        vec![child(), child()]
                    },
                );
            }
            PartialRegistry { bodies }
        });
        let root = [Node::PartialCall {
            name: "part0".into(),
            registry: Some(PartialRegistryRef::Strong(registry)),
            site_id: None,
        }];
        assert_eq!(analyze_recursive_partials(&root), (false, 40));
    }

    #[test]
    fn widthratio_with_asvar_renders_nothing_when_rendered_alone() {
        let mut context = Context::new();
        context.set("p".to_string(), Value::Integer(5));
        let with_asvar = Node::WidthRatio {
            value: "p".into(),
            max_value: "10".into(),
            max_width: "100".into(),
            asvar: Some("w".into()),
        };
        let without = Node::WidthRatio {
            value: "p".into(),
            max_value: "10".into(),
            max_width: "100".into(),
            asvar: None,
        };
        // The gate-off sibling: the same node WITHOUT `as` must render the
        // value, so "renders nothing" cannot pass for an unrelated reason.
        assert_eq!(render(&without, &context), "50");
        assert_eq!(render(&with_asvar, &context), "");
    }

    #[test]
    fn an_asvar_node_carries_the_assign_tags_wildcard_dependency() {
        //! A context-mutating node must always re-render under partial render.
        //!
        //! `Node::AssignTag` emits `"*"` for exactly this reason — it mutates
        //! the context for LATER SIBLINGS, so skipping it because its own
        //! operands are unchanged means the binding never happens and every
        //! sibling that reads the name sees nothing. The `as <var>` forms have
        //! the identical effect and so need the identical dep (#2355), which
        //! the first version of that fix missed.
        //!
        //! The EMITTING form is the gate-off sibling: it has no such effect
        //! and must keep its precise dep set, so `"*"` there would be a
        //! silent performance regression on every `{% widthratio %}` in a
        //! partially-rendered template.
        use crate::parser::extract_per_node_deps;

        let emitting = vec![
            Node::WidthRatio {
                value: "p".into(),
                max_value: "10".into(),
                max_width: "100".into(),
                asvar: None,
            },
            Node::FirstOf {
                args: vec!["p".into()],
                asvar: None,
            },
        ];
        for deps in extract_per_node_deps(&emitting) {
            assert!(
                !deps.contains("*"),
                "an emitting form must not be a wildcard"
            );
            assert!(deps.contains("p"), "and must still depend on its operand");
        }

        let assigning = vec![
            Node::WidthRatio {
                value: "p".into(),
                max_value: "10".into(),
                max_width: "100".into(),
                asvar: Some("w".into()),
            },
            Node::FirstOf {
                args: vec!["p".into()],
                asvar: Some("v".into()),
            },
        ];
        for deps in extract_per_node_deps(&assigning) {
            assert!(deps.contains("*"), "an `as <var>` form must be a wildcard");
        }
    }

    #[test]
    fn firstof_with_asvar_renders_nothing_when_rendered_alone() {
        let mut context = Context::new();
        context.set("p".to_string(), Value::String("<b>".to_string()));
        let with_asvar = Node::FirstOf {
            args: vec!["p".into(), "'F'".into()],
            asvar: Some("v".into()),
        };
        let without = Node::FirstOf {
            args: vec!["p".into(), "'F'".into()],
            asvar: None,
        };
        assert_eq!(render(&without, &context), "&lt;b&gt;");
        assert_eq!(render(&with_asvar, &context), "");
    }
}

/// Convert a Value to f64 for arithmetic operations (widthratio)
trait ToF64 {
    fn to_f64(&self) -> Option<f64>;
}

impl ToF64 for Value {
    fn to_f64(&self) -> Option<f64> {
        match self {
            Value::Integer(i) => Some(*i as f64),
            Value::Float(f) => Some(*f),
            // `.trim()` because Python's `float(" 5 ")` is 5.0 — and the one
            // caller is `width_ratio`, whose contract is Python's `float()`.
            //
            // The underscores go through the shared rule (#2435): `float()`
            // accepts `_` between digits, so `{% widthratio "1_0" 2 100 %}` is
            // 500 in Django, and a bare `parse::<f64>()` refused it and
            // rendered nothing.
            Value::String(s) | Value::SafeString(s) | Value::ModelName(s, _) => {
                crate::filters::strip_python_underscores(s.trim())
                    .and_then(|cleaned| cleaned.parse::<f64>().ok())
            }
            Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
            // Delegates rather than re-parsing: `Value::as_f64` is the one
            // definition of what a Decimal is worth numerically (#1646).
            Value::Decimal(_) | Value::BigInt(_) => self.as_f64(),
            _ => None,
        }
    }
}

/// Render `{% now %}`'s Django date format characters.
///
/// Django uses PHP-style single-character format codes (e.g., "Y" for 4-digit
/// year). Each arm reproduces what the chrono `strftime` specifier it used
/// before #4222 printed, byte for byte; the jiff port changed the library, not
/// the output.
fn django_date_format(dt: &jiff::ZonedDateTime, django_fmt: &str) -> String {
    let mut result = String::new();
    let chars = django_fmt.chars();
    let mut escaped = false;
    let hour12 = match dt.hour() % 12 {
        0 => 12,
        h => h,
    };
    let name = |spec: &str| dt.strftime(spec).to_string();

    for c in chars {
        if escaped {
            result.push(c);
            escaped = false;
            continue;
        }
        if c == '\\' {
            escaped = true;
            continue;
        }
        match c {
            // Day
            'd' => result.push_str(&format!("{:02}", dt.day())), // 01-31
            'j' => result.push_str(&dt.day().to_string()),       // 1-31
            'D' => result.push_str(&name("%a")),                 // Mon
            'l' => result.push_str(&name("%A")),                 // Monday
            // Month
            'm' => result.push_str(&format!("{:02}", dt.month())), // 01-12
            'n' => result.push_str(&dt.month().to_string()),       // 1-12
            'M' => result.push_str(&name("%b")),                   // Jan
            'F' => result.push_str(&name("%B")),                   // January
            // Year
            'Y' => result.push_str(&format!("{:04}", dt.year())), // 2024
            'y' => result.push_str(&format!("{:02}", i32::from(dt.year()).rem_euclid(100))), // 24
            // Time
            'H' => result.push_str(&format!("{:02}", dt.hour())), // 00-23
            'i' => result.push_str(&format!("{:02}", dt.minute())), // 00-59
            's' => result.push_str(&format!("{:02}", dt.second())), // 00-59
            'G' => result.push_str(&dt.hour().to_string()),       // 0-23
            'g' => result.push_str(&hour12.to_string()),          // 1-12
            'A' => result.push_str(if dt.hour() < 12 { "AM" } else { "PM" }),
            'P' => {
                // Django's P format: "1 a.m.", "noon", "midnight"
                let ampm = if dt.hour() < 12 { "a.m." } else { "p.m." };
                if dt.minute() == 0 {
                    if dt.hour() == 12 {
                        result.push_str("noon");
                    } else if dt.hour() == 0 {
                        result.push_str("midnight");
                    } else {
                        result.push_str(&format!("{} {}", hour12, ampm));
                    }
                } else {
                    result.push_str(&format!("{}:{:02} {}", hour12, dt.minute(), ampm));
                }
            }
            // Week/day-of-week
            'w' => result.push_str(&dt.weekday().to_sunday_zero_offset().to_string()), // 0 (Sun) - 6 (Sat)
            'W' => result.push_str(&format!("{:02}", dt.date().iso_week_date().week())), // ISO week number
            'S' => {
                // English ordinal suffix: st, nd, rd, th
                let suffix = match dt.day() {
                    1 | 21 | 31 => "st",
                    2 | 22 => "nd",
                    3 | 23 => "rd",
                    _ => "th",
                };
                result.push_str(suffix);
            }
            't' => {
                // Days in the month (28-31)
                result.push_str(&dt.date().days_in_month().to_string());
            }
            'L' => {
                // Leap year: True or False
                result.push_str(if dt.date().in_leap_year() {
                    "True"
                } else {
                    "False"
                });
            }
            // Timezone: chrono's `%Z` on a `Local` time printed the numeric
            // offset (`+01:00`), not an abbreviation.
            'e' => result.push_str(&filters::format_offset(dt.offset(), true)),
            // ISO 8601
            'c' => result.push_str(&format!(
                "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}{}",
                dt.year(),
                dt.month(),
                dt.day(),
                dt.hour(),
                dt.minute(),
                dt.second(),
                filters::format_offset(dt.offset(), true)
            )),
            // RFC 2822
            'r' => result.push_str(&format!(
                "{}, {:02} {} {:04} {:02}:{:02}:{:02} {}",
                name("%a"),
                dt.day(),
                name("%b"),
                dt.year(),
                dt.hour(),
                dt.minute(),
                dt.second(),
                filters::format_offset(dt.offset(), false)
            )),
            // Unix timestamp
            'U' => result.push_str(&dt.timestamp().as_second().to_string()),
            // Other
            'N' => result.push_str(&format!("{}.", name("%b"))), // Month abbrev AP style
            _ => result.push(c), // Pass through unrecognized chars (colons, spaces, etc.)
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lexer::tokenize;
    use crate::parser::parse;
    use indexmap::IndexMap;

    #[test]
    fn two_carried_models_without_a_handle_are_never_equal_3888() {
        // The class survives a snapshot (wire tag 5) and the live object does not. Equal-by-repr
        // would conflate two rows that print the same `__str__`, so a carrier with no handle to
        // ask is "not equal", never "equal".
        let carried = || {
            Value::Encoded(Box::new(djust_core::Encoded {
                type_name: "User".to_string(),
                display: "u0".to_string().into(),
                json: None,
                truthy: true,
                len: None,
                iterable: false,
                repr: "u0".to_string(),
                cmp_key: None,
                attrs: Default::default(),
                items: None,
                eq_class: Some(EqClass::Live),
                live: None,
            }))
        };
        assert!(!values_equal(&carried(), &carried()));
    }

    #[test]
    fn captured_literal_replay_requires_allowlisted_text_and_literal_arguments() {
        let mut context = Context::new();
        context.set("value_arg".into(), Value::String("-->".into()));
        for name in [
            "lower",
            "upper",
            "title",
            "capfirst",
            "cut",
            "escape",
            "force_escape",
            "linebreaksbr",
        ] {
            assert!(replayable_filter(name, None, &context), "{name}");
            assert!(replayable_filter(name, Some("\";\""), &context), "{name}");
            assert!(
                !replayable_filter(name, Some("value_arg"), &context),
                "{name}"
            );
        }
        for name in [
            "slice",
            "striptags",
            "default",
            "default_if_none",
            "yesno",
            "length",
            "length_is",
            "date",
            "time",
            "random",
            "pluralize",
            "add",
            "floatformat",
            "wordwrap",
            "custom",
        ] {
            assert!(
                !replayable_filter(name, Some("\"-->\""), &context),
                "{name}"
            );
        }
    }

    // ---- #2597: the scope stacks unwind on PANIC, not just on `Err` -------

    /// `{% localize %}` pushes a thread-local flag and pops it on the way
    /// out. The pop used to be a plain statement after the render call, so a
    /// PANIC in a child skipped it and leaked the flag onto the thread — and
    /// these are pooled worker threads, so the next render inherited a stale
    /// `localize` scope. `UseL10nGuard` moves the pop into `Drop`.
    #[test]
    fn the_localize_stack_unwinds_when_a_child_panics() {
        assert!(!use_l10n_forced_off(), "stack must start clean");

        let panicked = std::panic::catch_unwind(|| {
            USE_L10N_STACK.with(|s| s.borrow_mut().push(false));
            let _guard = UseL10nGuard;
            assert!(
                use_l10n_forced_off(),
                "the scope is active inside the block"
            );
            panic!("a child node blew up");
        });

        assert!(panicked.is_err(), "the panic must propagate");
        assert!(
            !use_l10n_forced_off(),
            "UseL10nGuard must have popped the stack while unwinding"
        );
    }

    /// The `{% localtime off %}` sibling: the saved zone comes back on the
    /// panic path too.
    #[test]
    fn the_active_timezone_is_restored_when_a_child_panics() {
        crate::timezone::set_active_timezone(Some("Europe/Paris"));

        let panicked = std::panic::catch_unwind(|| {
            let prev = crate::timezone::active_timezone_name();
            crate::timezone::set_active_timezone(None);
            let _guard = ActiveTimezoneGuard { prev };
            panic!("a child node blew up");
        });

        assert!(panicked.is_err(), "the panic must propagate");
        assert_eq!(
            crate::timezone::active_timezone_name().as_deref(),
            Some("Europe/Paris"),
            "ActiveTimezoneGuard must have restored the zone while unwinding"
        );
        crate::timezone::set_active_timezone(None);
    }

    // ---- #2597: and the RENDERER's use of them is pinned too --------------
    //
    // The two tests above construct the guards by hand, so they pin the
    // `Drop` impls and nothing else: reverting the `Node::Localize` /
    // `Node::LocalTime` arms to a plain push/render/pop leaves them green.
    // That is the decorative-pin class (#1859/#1860). The two below drive
    // the REAL `render_node_with_loader` dispatch with a child that panics,
    // so they go red the moment an arm stops binding its guard.

    /// A loader whose `load_template` panics — the smallest way to make a
    /// child node unwind through the real render dispatch. `{% include %}`
    /// is the one arm that calls out to the loader.
    struct PanickingLoader;

    impl TemplateLoader for PanickingLoader {
        fn shared_handle(&self) -> std::sync::Arc<dyn TemplateLoader + Send + Sync> {
            std::sync::Arc::new(PanickingLoader)
        }

        fn load_template(&self, _name: &str) -> Result<Vec<Node>> {
            panic!("a child node blew up mid-render");
        }
    }

    fn panicking_child() -> Node {
        Node::Include {
            origin: None,
            template: "\"boom.html\"".to_string(),
            with_vars: Vec::new(),
            only: false,
            site_id: None,
        }
    }

    struct NestedDynamicPanicLoader;

    impl TemplateLoader for NestedDynamicPanicLoader {
        fn shared_handle(&self) -> std::sync::Arc<dyn TemplateLoader + Send + Sync> {
            std::sync::Arc::new(NestedDynamicPanicLoader)
        }

        fn load_template(&self, name: &str) -> Result<Vec<Node>> {
            match name {
                "outer.html" => Ok(vec![Node::Include {
                    origin: None,
                    template: "inner_target".to_string(),
                    with_vars: Vec::new(),
                    only: false,
                    site_id: None,
                }]),
                "inner.html" => Ok(vec![panicking_child()]),
                _ => panic!(
                    "nested dynamic include child panicked at depth {}",
                    DYNAMIC_INCLUDE_DEPTH.with(|depth| depth.get())
                ),
            }
        }
    }

    #[test]
    fn nested_dynamic_include_guards_restore_depth_on_unwind() {
        let mut context = Context::new();
        context.set_guard_dynamic_recursive_partials(true);
        context.set(
            "outer_target".to_owned(),
            Value::String("outer.html".to_owned()),
        );
        context.set(
            "inner_target".to_owned(),
            Value::String("inner.html".to_owned()),
        );
        let outer = Node::Include {
            origin: None,
            template: "outer_target".to_owned(),
            with_vars: Vec::new(),
            only: false,
            site_id: None,
        };
        let before = DYNAMIC_INCLUDE_DEPTH.with(|depth| depth.get());
        assert_eq!(
            before, 0,
            "each test thread must begin without an include scope"
        );
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            render_node_with_loader_mut(&outer, &mut context, Some(&NestedDynamicPanicLoader))
        }));
        let payload = panicked.expect_err("the child panic must propagate");
        assert_eq!(
            payload.downcast_ref::<String>().map(String::as_str),
            Some("nested dynamic include child panicked at depth 2"),
            "both dynamic guards must be active at the panicking child"
        );
        assert_eq!(DYNAMIC_INCLUDE_DEPTH.with(|depth| depth.get()), before);
    }

    #[test]
    fn partial_panic_restores_marker_path_and_recursion_depth() {
        use crate::parser::{PartialRegistry, PartialRegistryRef};
        let registry = std::sync::Arc::new(PartialRegistry {
            bodies: std::collections::HashMap::from([
                ("bad".to_owned(), vec![panicking_child()]),
                ("good".to_owned(), vec![Node::Text("OK".to_owned())]),
            ]),
        });
        let call = |name: &str| Node::PartialCall {
            name: name.to_owned(),
            registry: Some(PartialRegistryRef::Strong(registry.clone())),
            site_id: Some("abcd_1".to_owned()),
        };
        let mut context = Context::new();
        context.set_dj_if_include_path("-iabcd_0");
        for _ in 0..65 {
            let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                render_node_with_loader_mut(&call("bad"), &mut context, Some(&PanickingLoader))
            }));
            assert!(panicked.is_err(), "the child panic must propagate");
            assert_eq!(context.dj_if_include_path(), "-iabcd_0");
        }
        assert_eq!(
            render_node_with_loader_mut(&call("good"), &mut context, Some(&PanickingLoader))
                .unwrap(),
            "OK"
        );
        assert_eq!(context.dj_if_include_path(), "-iabcd_0");
    }

    /// Drives `Node::Localize` through `render_node_with_loader` with a
    /// panicking child and asserts the thread-local `use_l10n` scope is
    /// clean afterwards. Reverting the arm to `push / render / pop` makes
    /// this fail.
    #[test]
    fn the_render_path_unwinds_the_localize_scope_when_a_child_panics() {
        assert!(!use_l10n_forced_off(), "stack must start clean");
        let node = Node::Localize {
            use_l10n: false,
            children: vec![panicking_child()],
        };
        let context = Context::new();

        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            render_node_with_loader(&node, &context, Some(&PanickingLoader))
        }));

        assert!(panicked.is_err(), "the panic must propagate");
        assert!(
            !use_l10n_forced_off(),
            "the Node::Localize arm must bind UseL10nGuard — a plain pop after \
             the render call leaks the scope onto this pooled thread"
        );
    }

    /// The `{% localtime off %}` twin, through the same real dispatch.
    #[test]
    fn the_render_path_restores_the_timezone_when_a_child_panics() {
        crate::timezone::set_active_timezone(Some("Europe/Paris"));
        let node = Node::LocalTime {
            use_tz: false,
            children: vec![panicking_child()],
        };
        let context = Context::new();

        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            render_node_with_loader(&node, &context, Some(&PanickingLoader))
        }));

        assert!(panicked.is_err(), "the panic must propagate");
        let restored = crate::timezone::active_timezone_name();
        crate::timezone::set_active_timezone(None);
        assert_eq!(
            restored.as_deref(),
            Some("Europe/Paris"),
            "the Node::LocalTime arm must bind ActiveTimezoneGuard — a plain \
             restore after the render call leaks the cleared zone"
        );
    }

    // ---- #2597: the `{% language %}` / `{% timezone %}` exit guard --------
    //
    // These two arms' observable state lives on the PYTHON side
    // (`translation.override` / `timezone._active`), and `cargo test` runs
    // with no interpreter, so the render-path equivalent of the two tests
    // above is unreachable from here. What IS reachable: the guard runs its
    // hook exactly once on each of the three ways out. The renderer's USE of
    // it is pinned structurally in `tests/test_scope_guard_pins_2597.rs`, and
    // end-to-end on the `Err` path by
    // `python/tests/test_i18n_tags_bridge_2558.py`'s
    // `test_language_scope_restores_after_a_raising_child` /
    // `test_timezone_scope_restores_on_exit_and_after_a_raising_child`, which
    // assert the ACTIVE LANGUAGE and ZONE afterwards.

    thread_local! {
        static SCOPE_EXIT_CALLS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    }

    fn counting_exit(_token: Option<&Py<PyAny>>) -> Result<()> {
        SCOPE_EXIT_CALLS.with(|c| c.set(c.get() + 1));
        Ok(())
    }

    fn failing_exit(_token: Option<&Py<PyAny>>) -> Result<()> {
        SCOPE_EXIT_CALLS.with(|c| c.set(c.get() + 1));
        Err(DjangoRustError::TemplateError("exit blew up".to_string()))
    }

    #[test]
    fn the_scope_exit_guard_runs_the_hook_while_unwinding() {
        SCOPE_EXIT_CALLS.with(|c| c.set(0));

        let panicked = std::panic::catch_unwind(|| {
            let _guard = ScopeExitGuard::new(None, counting_exit);
            panic!("a child node blew up");
        });

        assert!(panicked.is_err(), "the panic must propagate");
        assert_eq!(
            SCOPE_EXIT_CALLS.with(|c| c.get()),
            1,
            "Drop must run the exit hook once while unwinding"
        );
    }

    #[test]
    fn the_scope_exit_guard_releases_exactly_once_and_reports_failure() {
        SCOPE_EXIT_CALLS.with(|c| c.set(0));
        let guard = ScopeExitGuard::new(None, counting_exit);
        assert!(guard.release().is_ok());
        assert_eq!(
            SCOPE_EXIT_CALLS.with(|c| c.get()),
            1,
            "release() disarms Drop, so the hook runs exactly once"
        );

        SCOPE_EXIT_CALLS.with(|c| c.set(0));
        let guard = ScopeExitGuard::new(None, failing_exit);
        assert!(
            guard.release().is_err(),
            "release() hands the hook's own error back to the caller"
        );
        assert_eq!(SCOPE_EXIT_CALLS.with(|c| c.get()), 1);
    }

    // ---- #2558: the scope-node operand ------------------------------------

    #[test]
    fn a_scope_operand_resolves_literals_variables_and_none_distinctly() {
        let mut context = Context::new();
        context.set("lang".to_string(), Value::String("fr".to_string()));
        context.set("nothing".to_string(), Value::None);

        // A quoted literal loses its quotes through the ONE literal
        // recogniser — `{% language "de" %}` must switch to `de`, not to
        // the six-character string `"de"` (#2376).
        assert_eq!(
            scope_operand_string("\"de\"", &context),
            Some("de".to_string())
        );
        assert_eq!(
            scope_operand_string("'de'", &context),
            Some("de".to_string())
        );
        // A variable resolves.
        assert_eq!(
            scope_operand_string("lang", &context),
            Some("fr".to_string())
        );
        // Python `None` crosses as `None` — `translation.override(None)`
        // DEACTIVATES, which is not what `""` does.
        assert_eq!(scope_operand_string("nothing", &context), None);
        // A missing variable is `string_if_invalid`, i.e. `""` — and `""`
        // must stay distinguishable from `None` (measured on Django 5.2:
        // `[en-us]` against `[None]`).
        assert_eq!(
            scope_operand_string("absent", &context),
            Some(String::new())
        );
    }

    #[test]
    fn test_render_text() {
        let nodes = vec![Node::Text("Hello".to_string())];
        let context = Context::new();
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "Hello");
    }

    #[test]
    fn test_render_variable() {
        let nodes = vec![Node::Variable("name".to_string(), vec![], false)];
        let mut context = Context::new();
        context.set("name".to_string(), Value::String("World".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "World");
    }

    #[test]
    fn test_render_if_true() {
        let tokens = tokenize("{% if show %}visible{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(true));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "visible");
    }

    #[test]
    fn test_render_for() {
        let tokens = tokenize("{% for item in items %}{{ item }}{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "items".to_string(),
            Value::List(vec![
                Value::String("a".to_string()),
                Value::String("b".to_string()),
                Value::String("c".to_string()),
            ]),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "abc");
    }

    #[test]
    fn test_render_for_reversed() {
        let tokens = tokenize("{% for item in items reversed %}{{ item }}{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "items".to_string(),
            Value::List(vec![
                Value::String("a".to_string()),
                Value::String("b".to_string()),
                Value::String("c".to_string()),
            ]),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "cba");
    }

    #[test]
    fn test_render_for_reversed_numbers() {
        let tokens = tokenize("{% for num in numbers reversed %}{{ num }},{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "numbers".to_string(),
            Value::List(vec![
                Value::Integer(1),
                Value::Integer(2),
                Value::Integer(3),
            ]),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "3,2,1,");
    }

    #[test]
    fn test_render_for_normal_not_affected() {
        // Ensure normal for loops still work
        let tokens = tokenize("{% for item in items %}{{ item }}{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "items".to_string(),
            Value::List(vec![
                Value::String("x".to_string()),
                Value::String("y".to_string()),
                Value::String("z".to_string()),
            ]),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "xyz");
    }

    #[test]
    fn test_render_for_empty_with_items() {
        // Test that empty block is NOT rendered when list has items
        let tokens =
            tokenize("{% for item in items %}{{ item }}{% empty %}No items{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "items".to_string(),
            Value::List(vec![
                Value::String("a".to_string()),
                Value::String("b".to_string()),
            ]),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "ab");
        assert!(!result.contains("No items"));
    }

    #[test]
    fn test_render_for_empty_without_items() {
        // Test that empty block IS rendered when list is empty
        let tokens =
            tokenize("{% for item in items %}{{ item }}{% empty %}No items{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("items".to_string(), Value::List(vec![]));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "No items");
    }

    #[test]
    fn test_render_for_empty_null_iterable() {
        // Test that empty block IS rendered when iterable is null/missing
        let tokens =
            tokenize("{% for item in items %}{{ item }}{% empty %}No items{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new(); // items not set
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "No items");
    }

    #[test]
    fn test_render_for_empty_complex_content() {
        // Test that empty block can contain complex HTML
        let template = r#"{% for property in properties %}<tr><td>{{ property.name }}</td></tr>{% empty %}<tr><td colspan="6">No properties found. <a href="/add">Add property</a></td></tr>{% endfor %}"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("properties".to_string(), Value::List(vec![]));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(result.contains("No properties found"));
        assert!(result.contains("<a href=\"/add\">"));
        assert!(result.contains("colspan=\"6\""));
    }

    #[test]
    fn test_djust_audio_tag_escapes_the_manifest_into_fixed_markup() {
        let tokens = tokenize("{% djust_audio %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "djust_audio_manifest".to_string(),
            Value::String("{\"a\":\"<x>&'\"}".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(result.starts_with(
            "<div dj-audio=\"{&quot;a&quot;:&quot;&lt;x&gt;&amp;&#x27;&quot;}\"><div dj-update=\"ignore\""
        ));
        assert!(result.ends_with("</div></div>"));
        assert!(!result.contains("<x>"));
    }

    #[test]
    fn test_djust_audio_tag_without_manifest_is_an_error() {
        let tokens = tokenize("{% djust_audio %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let err = render_nodes(&nodes, &Context::new()).unwrap_err();
        assert!(err.to_string().contains("AudioMixin"), "{err}");
    }

    #[test]
    fn test_djust_audio_tag_with_a_none_manifest_is_an_error() {
        // The Python tag raises on `manifest is None`; so must the native one.
        let tokens = tokenize("{% djust_audio %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("djust_audio_manifest".to_string(), Value::None);
        let err = render_nodes(&nodes, &context).unwrap_err();
        assert!(err.to_string().contains("AudioMixin"), "{err}");
    }

    #[test]
    fn test_csrf_token_tag() {
        let tokens = tokenize("{% csrf_token %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "csrf_token".to_string(),
            Value::String("test-csrf-token-123".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(result.contains("<input type=\"hidden\""));
        assert!(result.contains("name=\"csrfmiddlewaretoken\""));
        assert!(result.contains("value=\"test-csrf-token-123\""));
    }

    #[test]
    fn test_csrf_token_tag_without_token_renders_empty() {
        // #696: When no CSRF token is in context, render nothing so
        // client.js falls through to reading the CSRF cookie instead.
        let tokens = tokenize("{% csrf_token %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            result.is_empty(),
            "Expected empty output without csrf_token in context, got: {result}"
        );
        assert!(
            !result.contains("CSRF_TOKEN_NOT_PROVIDED"),
            "Must not contain placeholder"
        );
    }

    #[test]
    fn test_static_tag() {
        let tokens = tokenize("{% static 'css/style.css' %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "STATIC_URL".to_string(),
            Value::String("/static/".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "/static/css/style.css");
    }

    #[test]
    fn test_static_tag_custom_url() {
        let tokens = tokenize("{% static \"images/logo.png\" %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "STATIC_URL".to_string(),
            Value::String("https://cdn.example.com/static/".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "https://cdn.example.com/static/images/logo.png");
    }

    #[test]
    fn test_comment_tag() {
        let tokens = tokenize("Before{% comment %}Hidden content{% endcomment %}After").unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "BeforeAfter");
    }

    #[test]
    fn test_with_tag() {
        let tokens = tokenize("{% with greeting=message %}{{ greeting }}{% endwith %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "message".to_string(),
            Value::String("Hello World".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "Hello World");
    }

    #[test]
    fn test_with_tag_multiple_vars() {
        let tokens = tokenize("{% with a=x b=y %}{{ a }} and {{ b }}{% endwith %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("x".to_string(), Value::String("foo".to_string()));
        context.set("y".to_string(), Value::String("bar".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "foo and bar");
    }

    #[test]
    fn test_with_tag_scoping() {
        // Test that variables inside with don't affect outer context
        let tokens =
            tokenize("{{ name }}{% with name=other %}{{ name }}{% endwith %}{{ name }}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("name".to_string(), Value::String("outer".to_string()));
        context.set("other".to_string(), Value::String("inner".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "outerinnerouter");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_and_operator() {
        let tokens = tokenize("{% if a and b %}yes{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(true));
        context.set("b".to_string(), Value::Bool(true));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "yes");

        context.set("b".to_string(), Value::Bool(false));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_or_operator() {
        let tokens = tokenize("{% if a or b %}yes{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(false));
        context.set("b".to_string(), Value::Bool(true));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "yes");

        context.set("b".to_string(), Value::Bool(false));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_not_and_not() {
        let tokens = tokenize("{% if not a and not b %}empty{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();

        // Both falsy -> should show
        let mut context = Context::new();
        context.set("a".to_string(), Value::List(vec![]));
        context.set("b".to_string(), Value::String(String::new()));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "empty");

        // a truthy -> should not show
        context.set("a".to_string(), Value::List(vec![Value::Integer(1)]));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_mixed_and_or_precedence() {
        // "and" binds tighter than "or": a or b and c == a or (b and c)
        let tokens = tokenize("{% if a or b and c %}yes{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();

        // a=false, b=true, c=false -> false or (true and false) -> false
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(false));
        context.set("b".to_string(), Value::Bool(true));
        context.set("c".to_string(), Value::Bool(false));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");

        // a=true, b=false, c=false -> true or (false and false) -> true
        context.set("a".to_string(), Value::Bool(true));
        context.set("b".to_string(), Value::Bool(false));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "yes");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_chained_and() {
        let tokens = tokenize("{% if a and b and c %}yes{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(true));
        context.set("b".to_string(), Value::Bool(true));
        context.set("c".to_string(), Value::Bool(true));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "yes");

        context.set("b".to_string(), Value::Bool(false));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_not_with_or() {
        // not a or b == (not a) or b
        let tokens = tokenize("{% if not a or b %}yes{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();

        // a=true, b=false -> (not true) or false -> false
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(true));
        context.set("b".to_string(), Value::Bool(false));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");

        // a=true, b=true -> (not true) or true -> true
        context.set("b".to_string(), Value::Bool(true));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "yes");

        // a=false, b=false -> (not false) or false -> true
        context.set("a".to_string(), Value::Bool(false));
        context.set("b".to_string(), Value::Bool(false));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "yes");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_in_list() {
        let tokens = tokenize("{% if item in items %}found{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("item".to_string(), Value::String("b".to_string()));
        context.set(
            "items".to_string(),
            Value::List(vec![
                Value::String("a".to_string()),
                Value::String("b".to_string()),
                Value::String("c".to_string()),
            ]),
        );
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "found");

        context.set("item".to_string(), Value::String("z".to_string()));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_in_string() {
        let tokens = tokenize("{% if sub in text %}found{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("sub".to_string(), Value::String("world".to_string()));
        context.set("text".to_string(), Value::String("hello world".to_string()));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "found");

        context.set("sub".to_string(), Value::String("xyz".to_string()));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");
    }

    /// `x in model` and `x not in model` both raise in Python, and smart-if reads a raise as false
    /// for BOTH, so neither takes the true branch (the `not in` negation must not flip it).
    #[test]
    fn test_membership_in_a_serialized_model_is_false_for_in_and_not_in() {
        let model: IndexMap<_, _> = [
            ("pk", "1"),
            ("__str__", "Account:a1"),
            ("__model__", "Account"),
            ("name", "a1"),
        ]
        .into_iter()
        .map(|(k, v)| {
            (
                djust_core::ObjectKey::Str(k.chars().collect()),
                if k == "__model__" {
                    Value::ModelName(v.chars().collect(), None)
                } else {
                    Value::String(v.chars().collect())
                },
            )
        })
        .collect();
        let mut context = Context::new();
        context.set("m".chars().collect(), Value::Object(Box::new(model)));
        for (src, want) in [
            ("{% if 'name' in m %}YES{% else %}NO{% endif %}", "NO"),
            ("{% if 'zzz' in m %}YES{% else %}NO{% endif %}", "NO"),
            ("{% if 'name' not in m %}YES{% else %}NO{% endif %}", "NO"),
            ("{% if 'zzz' not in m %}YES{% else %}NO{% endif %}", "NO"),
        ] {
            let tokens = tokenize(src).unwrap();
            let nodes = parse(&tokens).unwrap();
            assert_eq!(render_nodes(&nodes, &context).unwrap(), want, "{src}");
        }
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_in_dict() {
        // Django: "x in dict" checks dict keys
        let tokens = tokenize("{% if key in mydict %}found{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();

        let mut map = IndexMap::new();
        map.insert("2".into(), Value::Bool(true));
        map.insert("5".into(), Value::String("hello".to_string()));
        context.set("mydict".to_string(), Value::Object(Box::new(map)));

        // Key exists → found
        context.set("key".to_string(), Value::String("2".to_string()));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "found");

        // Key does not exist → placeholder
        context.set("key".to_string(), Value::String("99".to_string()));
        // Fix for DJE-053: false {% if %} blocks emit placeholder comment, not empty string
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");

        // An INTEGER needle does NOT match a STRING key, as Python's
        // `5 == "5"` is False (#2339).
        //
        // This asserted "found" until #2339, on the premise that djust's wire
        // format coerced dict keys to strings and the coercion was the only
        // thing keeping `{% if pk in d %}` alive. Measuring it showed the
        // render path has no such coercion — an int-keyed dict was not a
        // mapping at all — so the coercion protected nothing and only made
        // this cell wrong.
        context.set("key".to_string(), Value::Integer(5));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");

        // …and an INT-keyed dict IS matched by an int needle, which is the
        // case the coercion was said to protect and never did.
        let mut int_keyed = IndexMap::new();
        int_keyed.insert(djust_core::ObjectKey::Int(5), Value::Bool(true));
        context.set("mydict".to_string(), Value::Object(Box::new(int_keyed)));
        context.set("key".to_string(), Value::Integer(5));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "found");
        context.set("key".to_string(), Value::String("5".to_string()));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "<!--dj-if-->");
    }

    #[test]
    fn test_if_filter_in_dict() {
        // Tests: {% if val|stringformat:"s" in mydict %}
        let tokens =
            tokenize(r#"{% if val|stringformat:"s" in mydict %}found{% else %}nope{% endif %}"#)
                .unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();

        let mut map = IndexMap::new();
        map.insert("42".into(), Value::Bool(true));
        context.set("mydict".to_string(), Value::Object(Box::new(map)));

        // Integer value, filter converts to string "42", should match dict key
        context.set("val".to_string(), Value::Integer(42));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "found");

        // Non-matching value
        context.set("val".to_string(), Value::Integer(99));
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "nope");
    }

    #[test]
    fn test_auto_escape_variable() {
        // {{ var }} should auto-escape HTML special characters
        let tokens = tokenize("{{ content }}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "content".to_string(),
            Value::String("<script>alert(\"xss\")</script>".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(
            result,
            "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;"
        );
    }

    #[test]
    fn test_safe_filter_skips_escape() {
        // {{ var|safe }} should NOT auto-escape
        let tokens = tokenize("{{ content|safe }}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "content".to_string(),
            Value::String("<b>bold</b>".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "<b>bold</b>");
    }

    #[test]
    fn test_escape_filter_with_auto_escape() {
        // {{ var|escape }} should produce same result as {{ var }}
        let tokens = tokenize("{{ content|escape }}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "content".to_string(),
            Value::String("<b>\"hi\"</b>".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "&lt;b&gt;&quot;hi&quot;&lt;/b&gt;");
    }

    #[test]
    fn test_auto_escape_preserves_plain_text() {
        // Plain text without HTML chars should be unchanged
        let tokens = tokenize("Hello {{ name }}!").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("name".to_string(), Value::String("World".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "Hello World!");
    }

    // Tests for issue #295: VDOM diff bug with {% if %} removing elements

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_false_emits_placeholder() {
        // When {% if %} is false with no {% else %}, should emit comment placeholder
        let tokens = tokenize("{% if show %}content{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "<!--dj-if-->");
    }

    #[test]
    fn test_if_true_no_placeholder() {
        // When {% if %} is true, should render normally without placeholder
        let tokens = tokenize("{% if show %}content{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(true));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "content");
    }

    #[test]
    fn test_if_with_else_no_placeholder() {
        // When {% if %} has {% else %}, should not emit placeholder (else content is rendered)
        let tokens = tokenize("{% if show %}true{% else %}false{% endif %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "false");
        assert!(!result.contains("<!--dj-if-->"));
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_siblings_with_placeholder() {
        // Test that placeholder maintains sibling positions
        let template = "<div>{% if show %}item1{% endif %}<span>item2</span></div>";
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "<div><!--dj-if--><span>item2</span></div>");
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_multiple_if_blocks_with_placeholders() {
        // Test multiple conditional blocks
        let template = "{% if a %}A{% endif %}{% if b %}B{% endif %}{% if c %}C{% endif %}";
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(false));
        context.set("b".to_string(), Value::Bool(true));
        context.set("c".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "<!--dj-if-->B<!--dj-if-->");
    }

    // Tests for newly implemented Django template tags

    #[test]
    fn test_widthratio_basic() {
        let tokens = tokenize("{% widthratio value max_value max_width %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("value".to_string(), Value::Integer(175));
        context.set("max_value".to_string(), Value::Integer(200));
        context.set("max_width".to_string(), Value::Integer(100));
        let result = render_nodes(&nodes, &context).unwrap();
        // 175/200 * 100 = 87.5, rounds to 88
        assert_eq!(result, "88");
    }

    #[test]
    fn test_widthratio_zero_max() {
        let tokens = tokenize("{% widthratio value max_value 100 %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("value".to_string(), Value::Integer(50));
        context.set("max_value".to_string(), Value::Integer(0));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "0");
    }

    #[test]
    fn test_widthratio_progress_bar() {
        // The exact use case from issue #329
        let tokens =
            tokenize("<div style=\"width: {% widthratio value total 100 %}%\"></div>").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("value".to_string(), Value::Integer(75));
        context.set("total".to_string(), Value::Integer(100));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "<div style=\"width: 75%\"></div>");
    }

    #[test]
    fn test_firstof_first_truthy() {
        let tokens = tokenize("{% firstof var1 var2 var3 %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("var2".to_string(), Value::String("hello".to_string()));
        context.set("var3".to_string(), Value::String("world".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "hello");
    }

    #[test]
    fn test_firstof_fallback() {
        let tokens = tokenize(r#"{% firstof var1 var2 "fallback" %}"#).unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "fallback");
    }

    #[test]
    fn test_firstof_escapes_html() {
        let tokens = tokenize("{% firstof var1 %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "var1".to_string(),
            Value::String("<script>xss</script>".to_string()),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "&lt;script&gt;xss&lt;/script&gt;");
    }

    #[test]
    fn test_templatetag_openblock() {
        let tokens = tokenize("{% templatetag openblock %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "{%");
    }

    #[test]
    fn test_templatetag_openvariable() {
        let tokens = tokenize("{% templatetag openvariable %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        assert_eq!(render_nodes(&nodes, &context).unwrap(), "{{");
    }

    #[test]
    fn test_templatetag_all_types() {
        for (name, expected) in [
            ("openblock", "{%"),
            ("closeblock", "%}"),
            ("openvariable", "{{"),
            ("closevariable", "}}"),
            ("openbrace", "{"),
            ("closebrace", "}"),
            ("opencomment", "{#"),
            ("closecomment", "#}"),
        ] {
            let tokens = tokenize(&format!("{{% templatetag {name} %}}")).unwrap();
            let nodes = parse(&tokens).unwrap();
            let context = Context::new();
            assert_eq!(
                render_nodes(&nodes, &context).unwrap(),
                expected,
                "templatetag {name} failed"
            );
        }
    }

    #[test]
    fn test_spaceless() {
        let tokens =
            tokenize("{% spaceless %}<p>\n  <a href=\"foo\">Foo</a>\n</p>{% endspaceless %}")
                .unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "<p><a href=\"foo\">Foo</a></p>");
    }

    #[test]
    fn test_spaceless_preserves_text_spaces() {
        let tokens = tokenize("{% spaceless %}<p> Hello World </p>{% endspaceless %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        let result = render_nodes(&nodes, &context).unwrap();
        // Spaces inside text content should be preserved
        assert_eq!(result, "<p> Hello World </p>");
    }

    #[test]
    fn test_cycle_in_for_loop() {
        let tokens =
            tokenize("{% for item in items %}<tr class=\"{% cycle 'row1' 'row2' %}\">{{ item }}</tr>{% endfor %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "items".to_string(),
            Value::List(vec![
                Value::String("a".to_string()),
                Value::String("b".to_string()),
                Value::String("c".to_string()),
            ]),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(
            result,
            "<tr class=\"row1\">a</tr><tr class=\"row2\">b</tr><tr class=\"row1\">c</tr>"
        );
    }

    #[test]
    fn test_cycle_nested_for_loops() {
        // Inner loop cycle should not clobber outer loop cycle
        let tokens = tokenize(
            "{% for x in outer %}{% cycle 'A' 'B' %}{% for y in inner %}{% cycle '1' '2' '3' %}{% endfor %}{% endfor %}"
        ).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "outer".to_string(),
            Value::List(vec![
                Value::String("a".to_string()),
                Value::String("b".to_string()),
            ]),
        );
        context.set(
            "inner".to_string(),
            Value::List(vec![
                Value::String("x".to_string()),
                Value::String("y".to_string()),
            ]),
        );
        let result = render_nodes(&nodes, &context).unwrap();
        // Django's per-node state (#2556): the inner cycle is ONE node and
        // keeps advancing across the outer iterations — `A12B31`, measured
        // on Django 5.2.16. The pre-#2556 per-iteration counter rendered
        // `A12B12`, which Django never does.
        assert_eq!(result, "A12B31");
    }

    #[test]
    fn test_firstof_dotted_path() {
        let tokens = tokenize("{% firstof user.name \"anonymous\" %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        let mut user = IndexMap::new();
        user.insert("name".into(), Value::String("Alice".to_string()));
        context.set("user".to_string(), Value::Object(Box::new(user)));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "Alice");
    }

    // ---- #1692: firstof/cycle must honor the NAME-BASED safe_output_filters
    // whitelist (safe/urlize/...), completing #1660→#1672. ----

    #[test]
    fn test_firstof_safe_filter_not_double_escaped() {
        // {% firstof x|safe %} must NOT be re-escaped — `safe` is a name-based
        // safe_output_filter (matches the Variable arm).
        let tokens = tokenize("{% firstof x|safe %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("x".to_string(), Value::String("<b>hi</b>".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "<b>hi</b>");
    }

    #[test]
    fn test_firstof_nonsafe_filter_still_escaped() {
        // {% firstof x|upper %} — `upper` is NOT a safe_output_filter, so HTML
        // in its output must STILL be escaped (fail-safe: only whitelisted
        // names skip escaping).
        let tokens = tokenize("{% firstof x|upper %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("x".to_string(), Value::String("<b>hi</b>".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "&lt;B&gt;HI&lt;/B&gt;");
    }

    #[test]
    fn test_firstof_safe_then_plain_filter_re_taints() {
        // LAST-filter semantics: `{% firstof x|safe|upper %}` — `upper` is the
        // last filter and is NOT safe, so the value is re-tainted and escaped.
        let tokens = tokenize("{% firstof x|safe|upper %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("x".to_string(), Value::String("<b>hi</b>".to_string()));
        let result = render_nodes(&nodes, &context).unwrap();
        assert_eq!(result, "&lt;B&gt;HI&lt;/B&gt;");
    }

    #[test]
    fn test_now_basic_format() {
        // Test that {% now %} produces non-empty output with basic format
        let tokens = tokenize("{% now \"Y\" %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let context = Context::new();
        let result = render_nodes(&nodes, &context).unwrap();
        // Should be a 4-digit year
        assert_eq!(result.len(), 4);
        assert!(result.chars().all(|c| c.is_numeric()));
    }

    // Tests for issue #380: {% if %} inside HTML attribute values

    #[test]
    fn test_if_in_attribute_false_emits_empty_not_comment() {
        // #380: {% if %} inside attribute value must not emit <!--dj-if-->
        // when condition is false — that would produce malformed HTML.
        let template = r#"<div class="btn {% if active %}active{% endif %}"></div>"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("active".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            !result.contains("<!--dj-if-->"),
            "comment must not appear in attribute: {result}"
        );
        assert!(
            result.contains(r#"class="btn ""#),
            "expected empty class suffix: {result}"
        );
    }

    #[test]
    fn test_if_in_attribute_true_renders_content() {
        // #380: When condition is true the normal branch must still render.
        let template = r#"<div class="btn {% if active %}active{% endif %}"></div>"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("active".to_string(), Value::Bool(true));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            result.contains(r#"class="btn active""#),
            "expected active class: {result}"
        );
    }

    // Asserts `<!--dj-if-->` from a default Context: LiveView pin (#2519).
    #[cfg(feature = "liveview")]
    #[test]
    fn test_if_in_text_node_still_emits_comment() {
        // #380: Outside attribute context the <!--dj-if--> VDOM anchor must be preserved.
        let template = "<div>{% if show %}yes{% endif %}</div>";
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            result.contains("<!--dj-if-->"),
            "VDOM anchor must be present in text context: {result}"
        );
    }

    #[test]
    fn test_if_in_attribute_with_gt_in_value() {
        // Fix for review issue #2: bare > inside an attribute value must not
        // trick is_inside_html_tag_at() into thinking we are outside the tag.
        // e.g. title="a > b {% if show %}text{% endif %}" with show=False
        // must produce title="a > b " not title="a > b <!--dj-if-->".
        let template = r#"<div title="a > b {% if show %}text{% endif %}"></div>"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            !result.contains("<!--dj-if-->"),
            "comment must not appear in attribute with > in value: {result}"
        );
        assert!(
            result.contains(r#"title="a > b ""#),
            "expected clean attribute value: {result}"
        );
    }

    #[test]
    fn test_if_in_attribute_with_single_quote_gt() {
        // Same check with single-quoted attribute value.
        let template = r#"<div title='x > y {% if show %}yes{% endif %}'></div>"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("show".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            !result.contains("<!--dj-if-->"),
            "comment must not appear in single-quoted attribute with > in value: {result}"
        );
    }

    #[test]
    fn test_elif_in_attribute_both_false_emits_empty_not_comment() {
        // #382: {% if a %}...{% elif b %}...{% endif %} inside an attribute value
        // with both a=false and b=false must emit "" not "<!--dj-if-->".
        let template = r#"<div class="{% if a %}one{% elif b %}two{% endif %}"></div>"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(false));
        context.set("b".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            !result.contains("<!--dj-if-->"),
            "comment must not appear in attribute when elif is false: {result}"
        );
        assert!(
            result.contains(r#"class="""#),
            "expected empty attribute value: {result}"
        );
    }

    #[test]
    fn test_elif_in_attribute_elif_branch_renders() {
        // #382: when a=false and b=true, the elif branch content must render.
        let template = r#"<div class="{% if a %}one{% elif b %}two{% endif %}"></div>"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(false));
        context.set("b".to_string(), Value::Bool(true));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            result.contains(r#"class="two""#),
            "elif true branch must render in attribute: {result}"
        );
    }

    #[test]
    fn test_multiple_elif_in_attribute_all_false_emits_empty_not_comment() {
        // #382: 3-branch elif chain inside an attribute with a=b=c=false must
        // emit "" not "<!--dj-if-->". Verifies in_tag_context propagates through
        // all recursive parse_if_block calls, not just the first elif.
        let template = r#"<div class="{% if a %}a{% elif b %}b{% elif c %}c{% endif %}"></div>"#;
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set("a".to_string(), Value::Bool(false));
        context.set("b".to_string(), Value::Bool(false));
        context.set("c".to_string(), Value::Bool(false));
        let result = render_nodes(&nodes, &context).unwrap();
        assert!(
            !result.contains("<!--dj-if-->"),
            "comment must not appear in attribute with 3-branch elif all false: {result}"
        );
        assert!(
            result.contains(r#"class="""#),
            "expected empty attribute value: {result}"
        );
    }

    #[test]
    fn test_value_list_serializes_as_json() {
        // value_to_arg_string should serialize Value::List as JSON
        // so Python tag handlers receive structured data, not "[List]"
        let list = Value::List(vec![
            Value::String("a".to_string()),
            Value::Integer(1),
            Value::Bool(true),
        ]);
        let json = serde_json::to_string(&list).unwrap();
        assert_eq!(json, r#"["a",1,true]"#);
    }

    #[test]
    fn test_value_object_serializes_as_json() {
        // value_to_arg_string should serialize Value::Object as JSON
        let mut map = IndexMap::new();
        map.insert("key".into(), Value::String("val".to_string()));
        let obj = Value::Object(Box::new(map));
        let json = serde_json::to_string(&obj).unwrap();
        assert_eq!(json, r#"{"key":"val"}"#);
    }

    #[test]
    fn test_value_scalar_to_string_not_json() {
        // Scalars should use to_string(), not JSON serialization
        assert_eq!(Value::Integer(42).to_string(), "42");
        // `True`, not `"true"` — Python's `str(True)` (#2203).
        assert_eq!(Value::Bool(true).to_string(), "True");
        assert_eq!(Value::String("hello".to_string()).to_string(), "hello");
    }

    // ---- #2042: shared arg-encoding helper contract -----------------------
    // These pin the shared `value_to_arg_string` / `resolve_tag_arg` helpers
    // that ALL THREE tag-dispatch paths (CustomTag, AssignTag, BlockCustomTag)
    // now route through. `resolve_tag_arg` is the exact function the AssignTag
    // and BlockCustomTag arms invoke, so these unit tests exercise that path's
    // resolution logic directly (Python-free). The end-to-end BlockCustomTag
    // dispatch is covered in tests/test_block_custom_tag_arg_json_2042.rs.

    fn obj_ctx() -> Context {
        let mut ctx = Context::new();
        ctx.set(
            "items".to_string(),
            Value::List(vec![
                Value::Integer(1),
                Value::Integer(2),
                Value::Integer(3),
            ]),
        );
        let mut obj = IndexMap::new();
        obj.insert("key".into(), Value::String("val".to_string()));
        ctx.set("obj".to_string(), Value::Object(Box::new(obj)));
        ctx.set("count".to_string(), Value::Integer(42));
        ctx.set("name".to_string(), Value::String("hello".to_string()));
        ctx
    }

    /// `{% for %}`'s own normalisation and `filters::iter_values` answer
    /// RELATED questions, and this pins the exact relation (#1646, #2466).
    ///
    /// The `Node::For` arm does NOT call `iter_values` — it has its own match
    /// that turns a `String` / `Object` / `DictView` / `sized_empty` `Encoded`
    /// into a `List` and lets everything else fall to the refusal arm. Two
    /// implementations of "what does this value iterate to", which is the
    /// shape that keeps coming back here. They agree today; this is what goes
    /// red when one of them grows a shape the other does not.
    ///
    /// They are NOT the same question, and Django is why. `ForNode.render`
    /// reads `__len__` when the object has one; the iterating filters are
    /// comprehensions and call `iter()`. So the for-arm's iterable set is
    /// `iter_values`'s Some-set PLUS `Value::None` (Django's `values is None`
    /// arm) PLUS an `Encoded` that is `sized_empty` without being `iterable` —
    /// a class with a zero `__len__` and no `__iter__`, which renders the
    /// `{% empty %}` block here and raises from `|safeseq`, exactly as it does
    /// on Django.
    ///
    /// Written as an EQUIVALENCE over that stated relation, so a REMOVED arm
    /// reddens it as loudly as an added one — and the `(sized_empty,
    /// !iterable)` sample is what makes the extra term reachable rather than
    /// decorative.
    #[test]
    fn for_iterability_agrees_with_iter_values() {
        let samples = vec![
            Value::Missing,
            Value::None,
            Value::Bool(true),
            Value::Integer(7),
            Value::Float(1.5),
            Value::Decimal("1.50".to_string()),
            Value::BigInt("123456789012345678901".to_string()),
            Value::String("ab".to_string()),
            Value::String(String::new()),
            Value::List(vec![Value::Integer(1)]),
            Value::List(Vec::new()),
            Value::Tuple(vec![Value::Integer(1)]),
            Value::Object(Box::new(IndexMap::new())),
            // A serialized model: `list(model)` raises, so BOTH probes say "not iterable".
            Value::Object(
                [
                    ("__str__", "Account:a1"),
                    ("__model__", "Account"),
                    ("pk", "1"),
                ]
                .into_iter()
                .map(|(k, v)| {
                    (
                        djust_core::ObjectKey::Str(k.chars().collect()),
                        if k == "__model__" {
                            Value::ModelName(v.chars().collect(), None)
                        } else {
                            Value::String(v.chars().collect())
                        },
                    )
                })
                .collect::<indexmap::IndexMap<_, _>>()
                .into(),
            ),
            // A dict that merely carries a text `__str__` is user data and iterates its keys.
            Value::Object(
                [("__str__", "lbl"), ("k1", "v1")]
                    .into_iter()
                    .map(|(k, v)| {
                        (
                            djust_core::ObjectKey::Str(k.chars().collect()),
                            Value::String(v.chars().collect()),
                        )
                    })
                    .collect::<indexmap::IndexMap<_, _>>()
                    .into(),
            ),
            Value::DictView {
                kind: djust_core::DictViewKind::Keys,
                items: vec![Value::Integer(1)],
            },
            // A datetime: no `__len__`, `list(dt)` raises, so BOTH probes must
            // say "not iterable".
            Value::Encoded(Box::new(djust_core::Encoded {
                type_name: "datetime.datetime".to_string(),
                display: "2020-01-01 03:04:05".to_string().into(),
                json: Some("2020-01-01T03:04:05".to_string()),
                truthy: true,
                len: None,
                iterable: false,
                repr: "datetime.datetime(2020, 1, 1, 3, 4, 5)".to_string(),
                cmp_key: Some(djust_core::CmpKey {
                    domain: djust_core::CMP_DOMAIN_DATETIME_NAIVE,
                    hi: 737425,
                    lo: 11_045_000_000,
                }),
                attrs: Default::default(),
                items: None,
                eq_class: None,
                live: None,
            })),
            // A `set()`: `len` 0 and iterable, so both probes say
            // "iterates to nothing".
            Value::Encoded(Box::new(djust_core::Encoded {
                type_name: "set".to_string(),
                display: "set()".to_string().into(),
                json: Some("set()".to_string()),
                truthy: false,
                len: Some(0),
                iterable: true,
                repr: "set()".to_string(),
                cmp_key: None,
                attrs: Default::default(),
                items: Some(vec![]),
                eq_class: None,
                live: None,
            })),
            // A `{'a'}`: truthy, `len` 1, and its item carried (#2477/#2489).
            // Without it every `Encoded` sample here is EMPTY, and the sweep
            // could not tell "the for-arm reads the items" from "the for-arm
            // always renders nothing".
            Value::Encoded(Box::new(djust_core::Encoded {
                type_name: "set".to_string(),
                display: "{'a'}".to_string().into(),
                json: Some("{'a'}".to_string()),
                truthy: true,
                len: Some(1),
                iterable: true,
                repr: "{'a'}".to_string(),
                cmp_key: None,
                attrs: Default::default(),
                items: Some(vec![Value::String("a".to_string())]),
                eq_class: None,
                live: None,
            })),
            // A falsy `__iter__` class with NO `__len__`: Django's `ForNode`
            // has no length to read, so it `list()`s the object and renders
            // the item. `len` is `None` here and the for-arm must still
            // iterate — which is why that arm reads `items`, not `len`.
            Value::Encoded(Box::new(djust_core::Encoded {
                type_name: "FalsyIterable".to_string(),
                display: "FalsyIterable()".to_string().into(),
                json: Some("FalsyIterable()".to_string()),
                truthy: false,
                len: None,
                iterable: true,
                repr: "FalsyIterable()".to_string(),
                cmp_key: None,
                attrs: Default::default(),
                items: Some(vec![Value::String("x".to_string())]),
                eq_class: None,
                live: None,
            })),
            // A zero-`__len__` class with no `__iter__`: `{% for %}` renders
            // the empty branch, `iter_values` refuses. The one sample that
            // makes the two questions distinguishable.
            Value::Encoded(Box::new(djust_core::Encoded {
                type_name: "LenZero".to_string(),
                display: "<LenZero object>".to_string().into(),
                json: Some("<LenZero object>".to_string()),
                truthy: false,
                len: Some(0),
                iterable: false,
                repr: "<LenZero object>".to_string(),
                cmp_key: None,
                attrs: Default::default(),
                items: None,
                eq_class: None,
                live: None,
            })),
        ];
        // `Value::None` and `Value::Missing` are Django's `values is None`
        // arm: `ForNode` turns them into `[]` and renders the empty branch,
        // and `iter_values` answers `Some(vec![])` for `Missing` for the same
        // reason. `None` is the one place the two spellings differ, and it
        // differs in the SAME direction (both render), so it is exercised
        // through the rendered output rather than excluded.
        let mut refusing = 0;
        for value in &samples {
            let mut ctx = Context::new();
            ctx.set("p".to_string(), value.clone());
            // The node is built rather than parsed: this test module has no
            // parser entry point, and the arm under test is the renderer's.
            let node = Node::For {
                var_names: vec!["x".to_string()],
                iterable: "p".to_string(),
                reversed: false,
                nodes: vec![Node::Text("[item]".to_string())],
                empty_nodes: vec![Node::Text("[empty]".to_string())],
            };
            let rendered = render_node_with_loader::<NoOpLoader>(&node, &ctx, None);
            let refuses = rendered.is_err();
            let for_iterable = filters::iter_values(value)
                .expect("no live handle")
                .is_some()
                || matches!(value, Value::None)
                || matches!(value, Value::Encoded(e) if e.len == Some(0) || e.items.is_some());
            let expected = !for_iterable;
            assert_eq!(
                refuses, expected,
                "{{% for %}} and iter_values disagree about {value:?}: \
                 for-refuses={refuses}, iter_values-refuses={expected}",
            );
            if refuses {
                refusing += 1;
            }
        }
        // The canary: the sweep is not vacuous in either direction. Seven of the
        // samples refuse and eleven do not, so a change that made EVERYTHING
        // refuse — or nothing — cannot pass by making the equality trivially
        // true.
        assert_eq!(refusing, 7, "expected exactly seven refusing samples");
        assert_eq!(samples.len(), 21);
        // Non-vacuity for the extra term: the zero-`len`-and-not-iterable
        // sample must be one the two probes DISAGREE about, or the relation
        // above is indistinguishable from a plain equality.
        let split = samples
            .iter()
            .filter(|v| {
                matches!(v, Value::Encoded(e) if e.len == Some(0) && e.items.is_none() && !e.iterable)
            })
            .count();
        assert_eq!(
            split, 1,
            "the asymmetric sample is what makes this test able to fail"
        );
        // And non-vacuity for the ITEMS half (#2477/#2489): at least one
        // sample must carry items, or the for-arm's second clause is dead and
        // a mutation deleting it would go unnoticed.
        let carrying = samples
            .iter()
            .filter(|v| matches!(v, Value::Encoded(e) if e.items.as_ref().is_some_and(|i| !i.is_empty())))
            .count();
        assert_eq!(
            carrying, 2,
            "the item-carrying samples are what pin the for-arm"
        );
    }

    #[test]
    fn value_to_arg_string_encodes_structured_but_not_scalars() {
        // The single source of truth for arg encoding: list/object -> JSON,
        // scalars -> Display.
        let list = Value::List(vec![Value::Integer(1), Value::Integer(2)]);
        assert_eq!(value_to_arg_string(&list), "[1,2]");
        let mut map = IndexMap::new();
        map.insert("key".into(), Value::String("val".to_string()));
        assert_eq!(
            value_to_arg_string(&Value::Object(Box::new(map))),
            r#"{"key":"val"}"#
        );
        assert_eq!(value_to_arg_string(&Value::Integer(42)), "42");
        // Scalars go through Display, so this follows it to `True` (#2203).
        assert_eq!(value_to_arg_string(&Value::Bool(true)), "True");
        assert_eq!(value_to_arg_string(&Value::String("hi".to_string())), "hi");
    }

    /// #3895: which list/dict operands cross the standins-only typed channel. A member the JSON
    /// text loses (a `SafeString`, a non-finite float, a namedtuple), at any depth, makes the
    /// operand cross; plain data, including a finite float and a plain string with markup,
    /// does not; a scalar is never this rule's.
    #[test]
    fn text_loses_a_member_names_only_what_the_json_text_drops() {
        let row = |cell: Value| {
            let mut map = IndexMap::new();
            map.insert("id".into(), Value::Integer(1));
            map.insert("name".into(), cell);
            Value::List(vec![Value::Object(Box::new(map))])
        };
        assert!(text_loses_a_member(&row(Value::SafeString(
            "<i>N</i>".into()
        ))));
        assert!(text_loses_a_member(&row(Value::Float(f64::NAN))));
        assert!(text_loses_a_member(&row(Value::Float(f64::INFINITY))));
        assert!(text_loses_a_member(&row(Value::Float(f64::NEG_INFINITY))));
        assert!(text_loses_a_member(&Value::List(vec![Value::named_tuple(
            "Col".into(),
            vec!["key".into()],
            vec![Value::String("name".into())]
        )])));
        // Nested deeper than a row: a cell holding a list.
        assert!(text_loses_a_member(&row(Value::List(vec![
            Value::SafeString("x".into())
        ]))));
        assert!(!text_loses_a_member(&row(Value::String(
            "<b>plain</b>".into()
        ))));
        assert!(!text_loses_a_member(&row(Value::Float(1.5))));
        assert!(!text_loses_a_member(&row(Value::None)));
        assert!(!text_loses_a_member(&Value::List(vec![])));
        // A row with a key that is not text (JSON would make `1` the text `"1"`).
        let mut int_keyed = IndexMap::new();
        int_keyed.insert(djust_core::ObjectKey::Int(1), Value::String("a".into()));
        assert!(text_loses_a_member(&Value::List(vec![Value::Object(
            Box::new(int_keyed)
        )])));
        // A scalar operand is not a container: the existing rules decide it.
        assert!(!text_loses_a_member(&Value::SafeString("x".into())));
        assert!(!text_loses_a_member(&Value::Float(f64::NAN)));
    }

    // ---- #2416: the CustomTag argument channel's (text, SafeData) pair -----

    #[test]
    fn tag_arg_marks_only_a_safe_string_value() {
        // The security boundary of #2416, spelled as a table. `SafeString` is a
        // `str` subclass in Django, so ONLY a string can be `SafeData` — and a
        // container's JSON encoding is structure the renderer synthesized
        // rather than bytes anyone vouched for.
        let s = Value::String("<b>".to_string());
        assert!(tag_arg(&s, true).safe, "a safe string must be marked");
        assert!(!tag_arg(&s, false).safe, "an unmarked string must not be");
        for value in [
            Value::Integer(5),
            Value::Float(1.5),
            Value::Bool(true),
            Value::None,
            Value::List(vec![Value::String("<b>".to_string())]),
        ] {
            assert!(
                !tag_arg(&value, true).safe,
                "a non-string was marked: {value:?}"
            );
        }
        // The text is `value_to_arg_string`'s, marked or not — this carries
        // only the safety BIT, never a different encoding.
        assert_eq!(tag_arg(&s, true).text, "<b>");
        assert_eq!(tag_arg(&s, false).text, "<b>");
    }

    #[test]
    fn resolve_custom_tag_arg_unquotes_and_marks_a_literal() {
        let ctx = obj_ctx();
        // Django's `Variable.__init__` strips the quotes AND `mark_safe`s.
        for token in ["\"<b>\"", "'<b>'"] {
            let arg = resolve_custom_tag_arg(token, &ctx);
            assert_eq!(arg.text, "<b>", "{token}");
            assert!(arg.safe, "{token}");
        }
        // A literal with no markup loses its quotes too — the half a
        // markup-bearing literal could not show.
        assert_eq!(resolve_custom_tag_arg("\"post\"", &ctx).text, "post");
        // The literal test runs BEFORE the `key=value` split, so a literal
        // carrying an `=` stays one argument.
        let eq = resolve_custom_tag_arg("\"a=b\"", &ctx);
        assert_eq!(eq.text, "a=b");
        assert!(eq.safe);
        // A NUMBER is not marked: Django `mark_safe`s only the quoted branch.
        let five = resolve_custom_tag_arg("5", &ctx);
        assert_eq!(five.text, "5");
        assert!(!five.safe);
    }

    #[test]
    fn resolve_custom_tag_arg_carries_the_contexts_grant() {
        let mut ctx = obj_ctx();
        ctx.set("marked".to_string(), Value::String("<b>".to_string()));
        ctx.mark_safe("marked".to_string());
        assert!(resolve_custom_tag_arg("marked", &ctx).safe);
        // …and only for the granted name.
        assert!(!resolve_custom_tag_arg("name", &ctx).safe);
        // An unresolved name keeps its raw token and no grant.
        let miss = resolve_custom_tag_arg("nope", &ctx);
        assert!(!miss.safe);
    }

    #[test]
    fn resolve_custom_tag_arg_never_marks_a_kwarg_composite() {
        // The transported text is `key=<value>`, not the value; marking it
        // would mark the `key=` bytes too. Left over-escaping, and unchanged
        // in every other respect.
        let mut ctx = obj_ctx();
        ctx.set("marked".to_string(), Value::String("<b>".to_string()));
        ctx.mark_safe("marked".to_string());
        let kw = resolve_custom_tag_arg("k=marked", &ctx);
        assert_eq!(kw.text, "k=<b>");
        assert!(!kw.safe);
        // A quoted kwarg value is still passed verbatim, quotes included.
        assert_eq!(resolve_custom_tag_arg("k=\"v\"", &ctx).text, "k=\"v\"");
        // And the structured encoding is untouched.
        assert_eq!(
            resolve_custom_tag_arg("rows=items", &ctx).text,
            "rows=[1,2,3]"
        );
    }

    #[test]
    fn every_handler_arg_construction_site_is_accounted_for() {
        // The caller SET, not a floor (#1125 / the v1.1.1-2 "grep for the
        // SINK" rule). Three dispatch arms build the `Vec<TagArg>` a registry
        // call receives, and exactly ONE of them carries the marker; a fourth
        // arm added later without a decision fails here rather than silently
        // shipping an unmarked channel.
        // Scanned over the PRODUCTION half only: this file's own test module
        // contains each of these strings as an assertion literal, and counting
        // those too makes every number 2 and the pin meaningless.
        let whole = include_str!("renderer.rs");
        let (src, tests) = whole
            .split_once("\n#[cfg(test)]\n")
            .expect("the test-module boundary moved; this pin scans the wrong half");
        assert!(
            tests.contains("every_handler_arg_construction_site_is_accounted_for"),
            "the split landed in the wrong place"
        );
        assert_eq!(
            src.matches("resolve_custom_tag_args(name, args, context)")
                .count(),
            1,
            "the CustomTag arm builds its args at exactly one site"
        );
        assert_eq!(
            src.matches("resolve_custom_tag_arg(arg, context)").count(),
            1,
            "`resolve_custom_tag_args` is the ONE caller of the marker-carrying \
             per-operand resolver"
        );
        // The #2423 policy short-circuit is INSIDE that site, and it hands back
        // a `plain` arg. Pinned mechanically because it is the security
        // decision of the #2416/#2423 merge: a passthrough token is a NAME the
        // handler will resolve, not bytes bound for the page, so it must never
        // carry a grant. An edit that switched it to `marked` — or dropped the
        // branch entirely, taking the policy with it — passes every behavioural
        // test `render_slot` has, because `render_slot` does not read its
        // argument's marker.
        // Two since #2547: the inline resolver and its block twin
        // (`resolve_block_tag_args`) — and NEITHER may mint a grant.
        assert_eq!(
            src.matches("return TagArg::plain(arg.clone());").count(),
            2,
            "the literal-passthrough positions (inline + block) must hand back an UNMARKED arg"
        );
        assert_eq!(
            src.matches("TagArg::marked(arg.clone())").count(),
            0,
            "a passthrough token must never carry a grant"
        );
        assert!(
            src.contains("tag_handler_resolve_positions(name)"),
            "the CustomTag arm stopped consulting the RESOLVE_ARG_POSITIONS policy"
        );
        assert_eq!(
            src.matches("TagArg::plain(resolve_tag_arg(arg, context))")
                .count(),
            1,
            "the BlockCustomTag arm"
        );
        assert_eq!(
            src.matches("plain_args(resolve_assign_tag_args(name, args, context))")
                .count(),
            2,
            "the two AssignTag arms — the sibling-aware loop and the standalone render"
        );
        // And no arm may go back to building a bare `Vec<String>` for a
        // registry call: the type is what makes the decision explicit.
        assert!(
            !src.contains("let resolved_args: Vec<String>"),
            "a dispatch arm is building untyped args again"
        );
    }

    #[test]
    fn resolve_tag_arg_json_encodes_list_and_object() {
        let ctx = obj_ctx();
        // Bare list / object names JSON-encode (not "[List]" / "[Object]").
        assert_eq!(resolve_tag_arg("items", &ctx), "[1,2,3]");
        assert_eq!(resolve_tag_arg("obj", &ctx), r#"{"key":"val"}"#);
    }

    #[test]
    fn resolve_tag_arg_scalars_unchanged() {
        let ctx = obj_ctx();
        assert_eq!(resolve_tag_arg("count", &ctx), "42");
        assert_eq!(resolve_tag_arg("name", &ctx), "hello");
    }

    #[test]
    fn resolve_tag_arg_kwarg_value_json_encoded() {
        let ctx = obj_ctx();
        assert_eq!(resolve_tag_arg("rows=items", &ctx), "rows=[1,2,3]");
        // Scalar key=value stays Display-formatted.
        assert_eq!(resolve_tag_arg("n=count", &ctx), "n=42");
    }

    #[test]
    fn value_channel_json_encodes_a_string_and_a_bool() {
        // A `String` is JSON-encoded so the handler can tell it from the raw
        // token an unresolved operand leaves behind (#2385).
        assert_eq!(
            value_channel_arg_string(&Value::String("ab".to_string())),
            r#""ab""#
        );
        // Embedded quotes/backslashes survive as JSON escapes, so the decode
        // gives back the original text.
        assert_eq!(
            value_channel_arg_string(&Value::String("a\"b\\c".to_string())),
            r#""a\"b\\c""#
        );
        // A `Decimal` also serializes as a JSON *string*, and must NOT take
        // that arm — a `Decimal` is not iterable in Python.
        assert_eq!(
            value_channel_arg_string(&Value::Decimal("1.5".to_string())),
            "1.5"
        );
        assert_eq!(
            value_channel_arg_string(&Value::BigInt("123456789012345678901".to_string())),
            "123456789012345678901"
        );
        // A `Bool` IS re-encoded, as of #2463: Python's `True` is not valid
        // JSON, so the handler's `json.loads` raised on it and it took the
        // "unresolved bare name" branch — answering NO GROUPS where Django
        // raises `TypeError: 'bool' object is not iterable`.
        assert_eq!(value_channel_arg_string(&Value::Bool(true)), "true");
        assert_eq!(value_channel_arg_string(&Value::Bool(false)), "false");
        assert_ne!(
            value_channel_arg_string(&Value::Bool(true)),
            value_to_arg_string(&Value::Bool(true))
        );
        // Everything else is byte-identical to the historical encoding.
        // `None` is here deliberately: its `Display` spelling is not JSON
        // either, but the mis-decode is HARMLESS — the handler's fallback
        // answers `None`, which is exactly Django's `if obj_list is None`
        // arm. Left alone rather than ridden along (#1079).
        for v in [
            Value::Integer(42),
            Value::None,
            Value::Float(1.5),
            Value::List(vec![Value::Integer(1)]),
        ] {
            assert_eq!(value_channel_arg_string(&v), value_to_arg_string(&v));
        }
    }

    #[test]
    fn resolve_tag_value_arg_distinguishes_a_string_from_a_raw_token() {
        let ctx = obj_ctx();
        // `name` holds "hello": quoted, so the handler reads a string.
        assert_eq!(resolve_tag_value_arg("name", &ctx), r#""hello""#);
        // An unresolved bare name keeps this channel's raw-token contract —
        // the two were indistinguishable before #2385.
        assert_eq!(resolve_tag_value_arg("nope", &ctx), "nope");
        // Structured values are unchanged (they were already JSON).
        assert_eq!(resolve_tag_value_arg("items", &ctx), "[1,2,3]");
        assert_eq!(resolve_tag_value_arg("count", &ctx), "42");
        // BOTH quote spellings of a literal normalize to the same JSON, which
        // is what Django's `Variable` does with them.
        assert_eq!(resolve_tag_value_arg("\"abc\"", &ctx), r#""abc""#);
        assert_eq!(resolve_tag_value_arg("'abc'", &ctx), r#""abc""#);
    }

    #[test]
    fn strip_quotes_needs_a_matching_pair() {
        assert_eq!(strip_quotes("\"ab\""), Some("ab"));
        assert_eq!(strip_quotes("'ab'"), Some("ab"));
        assert_eq!(strip_quotes("\"\""), Some(""));
        assert_eq!(strip_quotes("ab"), None);
        assert_eq!(strip_quotes("\"ab"), None);
        assert_eq!(strip_quotes("ab\""), None);
        // Not a pair: a lone quote must not be read as an empty literal.
        assert_eq!(strip_quotes("\""), None);
        assert_eq!(strip_quotes("'"), None);
        // Mismatched styles are not a pair either.
        assert_eq!(strip_quotes("\"ab'"), None);
    }

    #[test]
    fn resolve_tag_arg_unknown_name_and_quoted_literal_kept() {
        let ctx = obj_ctx();
        // Keyword operand not in context (regroup `by` / `as`) stays literal.
        assert_eq!(resolve_tag_arg("by", &ctx), "by");
        // Quoted string literal is passed through unchanged.
        assert_eq!(resolve_tag_arg("'grouper'", &ctx), "'grouper'");
        assert_eq!(resolve_tag_arg("\"grouper\"", &ctx), "\"grouper\"");
    }

    #[test]
    fn test_get_value_with_filter() {
        // get_value should resolve variables and apply pipe filters
        let mut context = Context::new();
        context.set(
            "items".to_string(),
            Value::List(vec![
                Value::String("a".to_string()),
                Value::String("b".to_string()),
                Value::String("c".to_string()),
            ]),
        );
        let result = get_value("items|length", &context).unwrap();
        assert_eq!(result.to_string(), "3");
    }

    #[test]
    fn test_get_value_with_chained_filters() {
        // get_value should handle chained filters like var|filter1|filter2
        let mut context = Context::new();
        context.set("name".to_string(), Value::String("hello".to_string()));
        let result = get_value("name|upper", &context).unwrap();
        assert_eq!(result.to_string(), "HELLO");
    }

    #[test]
    fn test_get_value_without_filter() {
        // get_value should still resolve plain variables
        let mut context = Context::new();
        context.set("count".to_string(), Value::Integer(42));
        let result = get_value("count", &context).unwrap();
        assert_eq!(result.to_string(), "42");
    }

    #[test]
    fn test_get_value_boolean_true_literal() {
        let context = Context::new();
        let val = get_value("True", &context).unwrap();
        assert!(
            matches!(val, Value::Bool(true)),
            "True should resolve to Bool(true)"
        );
        let val = get_value("true", &context).unwrap();
        assert!(
            matches!(val, Value::Bool(true)),
            "true should resolve to Bool(true)"
        );
    }

    #[test]
    fn test_get_value_boolean_false_literal() {
        let context = Context::new();
        let val = get_value("False", &context).unwrap();
        assert!(
            matches!(val, Value::Bool(false)),
            "False should resolve to Bool(false)"
        );
        let val = get_value("false", &context).unwrap();
        assert!(
            matches!(val, Value::Bool(false)),
            "false should resolve to Bool(false)"
        );
    }

    #[test]
    fn test_get_value_none_literal() {
        let context = Context::new();
        // The literal denotes Python's None singleton, so it resolves to
        // `Value::None` — NOT `Missing`, which means an ABSENT variable
        // (#2203). Both still satisfy `is None`; see `values_identity`.
        let val = get_value("None", &context).unwrap();
        assert!(
            matches!(val, Value::None),
            "None literal should be Value::None"
        );
        let val = get_value("none", &context).unwrap();
        assert!(
            matches!(val, Value::None),
            "none literal should be Value::None"
        );
    }

    #[test]
    fn test_get_value_context_shadows_literal() {
        // A context variable named "True" should take precedence over the literal
        let mut context = Context::new();
        context.set("True".to_string(), Value::String("not a bool".to_string()));
        let val = get_value("True", &context).unwrap();
        assert_eq!(val.to_string(), "not a bool");
    }

    // ----- #1483: `is` / `is not` identity operators -----

    fn render_if(template: &str, vars: Vec<(&str, Value)>) -> String {
        let tokens = tokenize(template).unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        for (k, v) in vars {
            context.set(k.to_string(), v);
        }
        render_nodes(&nodes, &context).unwrap()
    }

    #[test]
    fn test_values_identity() {
        // Null/Null -> true (Python `None is None`)
        assert!(values_identity(&Value::Missing, &Value::Missing));
        // Bool/Bool -> matches value (Python `True is True`, `False is False`)
        assert!(values_identity(&Value::Bool(true), &Value::Bool(true)));
        assert!(values_identity(&Value::Bool(false), &Value::Bool(false)));
        assert!(!values_identity(&Value::Bool(true), &Value::Bool(false)));
        // Mismatched singletons -> false
        assert!(!values_identity(&Value::Missing, &Value::Bool(false)));
        assert!(!values_identity(&Value::Bool(true), &Value::Missing));
        // Non-singletons -> always false (CPython interning is not contractual)
        assert!(!values_identity(&Value::Integer(5), &Value::Integer(5)));
        assert!(!values_identity(&Value::Float(1.0), &Value::Float(1.0)));
        assert!(!values_identity(
            &Value::String("a".to_string()),
            &Value::String("a".to_string())
        ));
    }

    #[test]
    fn test_if_is_none_true() {
        let result = render_if(
            "{% if val is None %}empty{% else %}filled{% endif %}",
            vec![("val", Value::Missing)],
        );
        assert_eq!(result, "empty");
    }

    #[test]
    fn test_if_is_none_false() {
        // 0 is not None — identity, not truthiness
        let result = render_if(
            "{% if val is None %}empty{% else %}filled{% endif %}",
            vec![("val", Value::Integer(0))],
        );
        assert_eq!(result, "filled");
    }

    #[test]
    fn test_if_is_not_none_true() {
        let result = render_if(
            "{% if some_float is not None %}set{% else %}unset{% endif %}",
            vec![("some_float", Value::Float(12.3))],
        );
        assert_eq!(result, "set");
    }

    #[test]
    fn test_if_is_not_none_false() {
        let result = render_if(
            "{% if val is not None %}set{% else %}unset{% endif %}",
            vec![("val", Value::Missing)],
        );
        assert_eq!(result, "unset");
    }

    #[test]
    fn test_if_is_true_singleton() {
        let result = render_if(
            "{% if flag is True %}yes{% else %}no{% endif %}",
            vec![("flag", Value::Bool(true))],
        );
        assert_eq!(result, "yes");
    }

    #[test]
    fn test_if_is_false_singleton() {
        let result = render_if(
            "{% if flag is False %}off{% else %}on{% endif %}",
            vec![("flag", Value::Bool(false))],
        );
        assert_eq!(result, "off");
    }

    #[test]
    fn test_if_is_not_true() {
        let result = render_if(
            "{% if flag is not True %}not-true{% else %}true{% endif %}",
            vec![("flag", Value::Bool(false))],
        );
        assert_eq!(result, "not-true");
    }

    #[test]
    fn test_if_is_non_singleton_not_identical() {
        // Python identity semantics: `5 is 5` does NOT contractually hold.
        let result = render_if(
            "{% if a is b %}same{% else %}diff{% endif %}",
            vec![("a", Value::Integer(5)), ("b", Value::Integer(5))],
        );
        assert_eq!(result, "diff");
    }

    #[test]
    fn test_if_is_combined_with_and() {
        // `is` / `is not` compose with the lower-precedence `and`.
        let result = render_if(
            "{% if a is not None and b is None %}match{% else %}nomatch{% endif %}",
            vec![("a", Value::Integer(7)), ("b", Value::Missing)],
        );
        assert_eq!(result, "match");
    }

    #[test]
    fn test_if_is_not_checked_before_is() {
        // Substring-ordering invariant: `x is not None` must be parsed as
        // `x  (is not)  None`, NOT `x  (is)  (not None)`. With val set to a
        // non-None value, `is not None` -> true. If " is " matched first,
        // the right operand would be "not None" and resolve incorrectly.
        let result = render_if(
            "{% if val is not None %}set{% else %}unset{% endif %}",
            vec![("val", Value::Integer(1))],
        );
        assert_eq!(result, "set");
    }

    #[test]
    fn test_if_variable_named_with_is_substring_no_false_match() {
        // A variable named "analysis" contains "is" but must not false-match
        // the operator branch — space-padding guards against this.
        let result = render_if(
            "{% if analysis %}has-analysis{% else %}none{% endif %}",
            vec![("analysis", Value::Bool(true))],
        );
        assert_eq!(result, "has-analysis");
    }

    // ---- #1722: context-processor vars must propagate into {% include %} ----
    //
    // Reporter symptom: a SafeString context-processor var ({{ theme_panel }})
    // renders correctly at the TOP LEVEL of a template but renders EMPTY inside
    // a nested {% include %} partial. A plain (non-safe) view-attr var
    // ({{ nav_items }}) DOES reach the same include — so the divergence is
    // specific to SafeString-marked values, not to includes in general.

    /// A tiny in-memory template loader for include tests.
    #[derive(Clone)]
    struct MapLoader {
        templates: std::collections::HashMap<String, Vec<Node>>,
    }

    impl MapLoader {
        fn new(entries: &[(&str, &str)]) -> Self {
            let mut templates = std::collections::HashMap::new();
            for (name, source) in entries {
                let tokens = tokenize(source).unwrap();
                let nodes = parse(&tokens).unwrap();
                templates.insert((*name).to_string(), nodes);
            }
            Self { templates }
        }
    }

    impl crate::inheritance::TemplateLoader for MapLoader {
        fn shared_handle(
            &self,
        ) -> std::sync::Arc<dyn crate::inheritance::TemplateLoader + Send + Sync> {
            std::sync::Arc::new(self.clone())
        }

        fn load_template(&self, name: &str) -> Result<Vec<Node>> {
            self.templates.get(name).cloned().ok_or_else(|| {
                DjangoRustError::TemplateError(format!("template not found: {name}"))
            })
        }
    }

    #[test]
    fn test_1722_safe_var_renders_at_top_level() {
        // Baseline: a SafeString-marked HTML var renders unescaped at top level.
        let tokens = tokenize("{{ theme_panel }}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "theme_panel".to_string(),
            Value::String("<div class=\"panel\">x</div>".to_string()),
        );
        context.mark_safe("theme_panel".to_string());
        let loader = MapLoader::new(&[]);
        let result = render_nodes_with_loader(&nodes, &context, Some(&loader)).unwrap();
        assert_eq!(result, "<div class=\"panel\">x</div>");
    }

    #[test]
    fn test_1722_safe_var_propagates_into_include() {
        // THE BUG: the same SafeString var, used inside an {% include %}, must
        // render non-empty (and unescaped) just like at top level.
        let loader = MapLoader::new(&[("_partial.html", "[{{ theme_panel }}]")]);
        let tokens = tokenize("{% include \"_partial.html\" %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "theme_panel".to_string(),
            Value::String("<div class=\"panel\">x</div>".to_string()),
        );
        context.mark_safe("theme_panel".to_string());
        let result = render_nodes_with_loader(&nodes, &context, Some(&loader)).unwrap();
        assert_eq!(
            result, "[<div class=\"panel\">x</div>]",
            "SafeString context-processor var must propagate into {{% include %}} unescaped (#1722)"
        );
    }

    #[test]
    fn test_1722_discriminator_plain_var_reaches_include() {
        // Discriminator from the report: a plain (non-safe) var DOES reach the
        // include. This guards against a regression that would "fix" #1722 by
        // breaking the working plain-var path.
        let loader = MapLoader::new(&[("_partial.html", "[{{ nav_items }}]")]);
        let tokens = tokenize("{% include \"_partial.html\" %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "nav_items".to_string(),
            Value::String("home,about".to_string()),
        );
        let result = render_nodes_with_loader(&nodes, &context, Some(&loader)).unwrap();
        assert_eq!(result, "[home,about]");
    }

    #[test]
    fn test_1722_safe_var_propagates_into_nested_include() {
        // Reporter's real shape: base -> include _start -> include _sidebar,
        // with the SafeString var used in the deepest partial.
        let loader = MapLoader::new(&[
            ("_start.html", "{% include \"_sidebar.html\" %}"),
            ("_sidebar.html", "<aside>{{ theme_panel }}</aside>"),
        ]);
        let tokens = tokenize("{% include \"_start.html\" %}").unwrap();
        let nodes = parse(&tokens).unwrap();
        let mut context = Context::new();
        context.set(
            "theme_panel".to_string(),
            Value::String("<b>P</b>".to_string()),
        );
        context.mark_safe("theme_panel".to_string());
        let result = render_nodes_with_loader(&nodes, &context, Some(&loader)).unwrap();
        assert_eq!(result, "<aside><b>P</b></aside>");
    }

    // -- #2243: mixed int/float equality -----------------------------------
    //
    // The Django differential lives in
    // `python/tests/test_float_int_equality_2243.py`; these pin the boundary
    // cases at the function, where the values are exact rather than routed
    // through a template literal.

    #[test]
    fn test_2243_int_eq_float_is_exact_not_epsilon() {
        assert!(int_eq_float(0, 0.0));
        assert!(int_eq_float(0, -0.0));
        assert!(int_eq_float(19, 19.0));
        assert!(int_eq_float(-19, -19.0));

        // Residues float arithmetic actually produces. An epsilon tolerance
        // calls the first two zero; Python does not.
        assert!(!int_eq_float(0, 0.1 + 0.2 - 0.3));
        assert!(!int_eq_float(0, 1.0 - 0.9 - 0.1));
        assert!(!int_eq_float(0, 1e-17));
        assert!(!int_eq_float(0, f64::MIN_POSITIVE));
        assert!(!int_eq_float(0, 5e-324));
    }

    #[test]
    fn test_2243_int_eq_float_beyond_f64_precision() {
        // `9007199254740993 as f64` IS `9007199254740992.0`, so the obvious
        // `a as f64 == b` spelling answers true here. Python answers false.
        assert!(!int_eq_float(9007199254740993, 9007199254740992.0));
        assert!(int_eq_float(9007199254740992, 9007199254740992.0));
        assert!(!int_eq_float((1i64 << 62) + 1, (1u64 << 62) as f64));
        assert!(int_eq_float(1i64 << 62, (1u64 << 62) as f64));
    }

    #[test]
    fn test_2243_int_eq_float_rejects_out_of_range_and_non_finite() {
        // `b as i64` saturates, so without the range guard these compare equal.
        assert!(!int_eq_float(i64::MAX, 1e300));
        assert!(!int_eq_float(i64::MIN, -1e300));
        assert!(!int_eq_float(i64::MAX, 9_223_372_036_854_775_808.0)); // 2^63
        assert!(int_eq_float(i64::MIN, -9_223_372_036_854_775_808.0)); // -2^63

        assert!(!int_eq_float(0, f64::NAN));
        assert!(!int_eq_float(0, f64::INFINITY));
        assert!(!int_eq_float(0, f64::NEG_INFINITY));
        assert!(!int_eq_float(0, 0.5));
        assert!(!int_eq_float(19, 19.5));
    }

    #[test]
    fn test_2243_values_equal_wires_both_operand_orders() {
        // Half a two-sided guard pinned is half a guard (#1859).
        assert!(values_equal(&Value::Float(0.0), &Value::Integer(0)));
        assert!(values_equal(&Value::Integer(0), &Value::Float(0.0)));
        assert!(!values_equal(&Value::Float(0.5), &Value::Integer(0)));
        assert!(!values_equal(&Value::Integer(0), &Value::Float(0.5)));

        // The arms this did not touch.
        assert!(values_equal(&Value::Integer(1), &Value::Integer(1)));
        assert!(values_equal(&Value::Float(1e-17), &Value::Float(0.0))); // epsilon, unchanged
        assert!(!values_equal(
            &Value::String("5".to_string()),
            &Value::Integer(5)
        ));
        assert!(!values_equal(&Value::None, &Value::Integer(0)));
        // Was pinned as-is here, NOT as correct, and #2244 corrected it: Django
        // says `True == 1` is true, since `bool` subclasses `int`.
        assert!(values_equal(&Value::Bool(true), &Value::Integer(1)));
    }

    // -----------------------------------------------------------------------
    // #2244 — a bool IS an integer to Python, in both comparison functions.
    // -----------------------------------------------------------------------

    #[test]
    fn test_2244_bool_as_int_substitutes_only_bools() {
        // `Value` has no `PartialEq`, so match the variant rather than compare.
        assert!(matches!(
            bool_as_int(&Value::Bool(true)),
            Some(Value::Integer(1))
        ));
        assert!(matches!(
            bool_as_int(&Value::Bool(false)),
            Some(Value::Integer(0))
        ));
        // Everything else is left alone — the substitution must not widen to
        // strings or None, which Django compares as themselves (#1079).
        assert!(bool_as_int(&Value::Integer(1)).is_none());
        assert!(bool_as_int(&Value::Float(1.0)).is_none());
        assert!(bool_as_int(&Value::String("1".to_string())).is_none());
        assert!(bool_as_int(&Value::None).is_none());
        assert!(bool_as_int(&Value::Missing).is_none());
    }

    #[test]
    fn test_2244_values_equal_compares_a_bool_as_its_integer() {
        // Both operand orders — half a two-sided guard pinned is half a guard
        // (#1859).
        let t = Value::Bool(true);
        let f = Value::Bool(false);
        assert!(values_equal(&t, &Value::Integer(1)));
        assert!(values_equal(&Value::Integer(1), &t));
        assert!(values_equal(&f, &Value::Integer(0)));
        assert!(values_equal(&Value::Integer(0), &f));
        assert!(!values_equal(&t, &Value::Integer(0)));
        assert!(!values_equal(&f, &Value::Integer(1)));
        assert!(!values_equal(&t, &Value::Integer(2)));

        // Floats reach the exact `int_eq_float` arms, not an epsilon.
        assert!(values_equal(&t, &Value::Float(1.0)));
        assert!(values_equal(&Value::Float(0.0), &f));
        assert!(values_equal(&Value::Float(-0.0), &f));
        assert!(!values_equal(&t, &Value::Float(1.5)));
        assert!(!values_equal(&f, &Value::Float(f64::NAN)));

        // NOT widened: Django says `"1" == True` and `None == False` are both
        // false, and both were false before this.
        assert!(!values_equal(&t, &Value::String("1".to_string())));
        assert!(!values_equal(&Value::String("True".to_string()), &t));
        assert!(!values_equal(&f, &Value::None));
        assert!(!values_equal(&Value::Missing, &f));
    }

    #[test]
    fn test_2244_values_equal_bool_vs_bool_is_untouched() {
        // The arm the substitution deliberately skips, so it stays live.
        assert!(values_equal(&Value::Bool(true), &Value::Bool(true)));
        assert!(values_equal(&Value::Bool(false), &Value::Bool(false)));
        assert!(!values_equal(&Value::Bool(true), &Value::Bool(false)));
        assert!(!values_equal(&Value::Bool(false), &Value::Bool(true)));
    }

    #[test]
    fn test_2244_try_compare_orders_a_bool_as_its_integer() {
        assert_eq!(try_compare(&Value::Bool(true), &Value::Integer(0)), Some(1));
        assert_eq!(
            try_compare(&Value::Integer(0), &Value::Bool(true)),
            Some(-1)
        );
        assert_eq!(
            try_compare(&Value::Bool(false), &Value::Integer(1)),
            Some(-1)
        );
        assert_eq!(
            try_compare(&Value::Integer(1), &Value::Bool(false)),
            Some(1)
        );
        assert_eq!(try_compare(&Value::Bool(true), &Value::Integer(1)), Some(0));
        assert_eq!(
            try_compare(&Value::Bool(false), &Value::Integer(0)),
            Some(0)
        );

        assert_eq!(try_compare(&Value::Bool(true), &Value::Float(0.5)), Some(1));
        assert_eq!(
            try_compare(&Value::Float(0.5), &Value::Bool(true)),
            Some(-1)
        );
        assert_eq!(
            try_compare(&Value::Bool(false), &Value::Float(0.0)),
            Some(0)
        );

        // No bool-vs-bool arm existed here, so this pair was 0 — "equal" — and
        // `{% if a > b %}` was false for `True > False`. Python orders them.
        assert_eq!(
            try_compare(&Value::Bool(true), &Value::Bool(false)),
            Some(1)
        );
        assert_eq!(
            try_compare(&Value::Bool(false), &Value::Bool(true)),
            Some(-1)
        );
        assert_eq!(try_compare(&Value::Bool(true), &Value::Bool(true)), Some(0));

        // Incomparable — and `None` rather than the `Some(0)` this used to
        // return (#2338). Python raises for `True > "1"`, so all four operators
        // are false; `Some(0)` made `>=` and `<=` answer True.
        assert_eq!(
            try_compare(&Value::Bool(true), &Value::String("1".to_string())),
            None
        );
        assert_eq!(try_compare(&Value::Bool(true), &Value::None), None);
    }

    #[test]
    fn test_2244_values_identity_does_not_widen() {
        // The asymmetry to preserve: `True is 1` is FALSE in Python, so `is`
        // must NOT get the substitution `==` and `<`/`>` just got.
        assert!(!values_identity(&Value::Bool(true), &Value::Integer(1)));
        assert!(!values_identity(&Value::Integer(1), &Value::Bool(true)));
        assert!(!values_identity(&Value::Bool(false), &Value::Integer(0)));
        assert!(!values_identity(&Value::Integer(0), &Value::Bool(false)));
        assert!(!values_identity(&Value::Bool(true), &Value::Float(1.0)));
        assert!(!values_identity(&Value::Bool(false), &Value::Float(0.0)));
        // `is` between two bools is unchanged — they are singletons.
        assert!(values_identity(&Value::Bool(true), &Value::Bool(true)));
        assert!(!values_identity(&Value::Bool(true), &Value::Bool(false)));
    }

    // -- #2335: sequence comparison ------------------------------------

    fn l(items: Vec<Value>) -> Value {
        Value::List(items)
    }

    fn t(items: Vec<Value>) -> Value {
        Value::Tuple(items)
    }

    #[test]
    fn test_2335_two_sequences_of_the_same_kind_compare_structurally() {
        assert!(values_equal(&l(vec![]), &l(vec![])));
        assert!(values_equal(
            &l(vec![Value::Integer(1), Value::Integer(2)]),
            &l(vec![Value::Integer(1), Value::Integer(2)])
        ));
        assert!(!values_equal(
            &l(vec![Value::Integer(1)]),
            &l(vec![Value::Integer(1), Value::Integer(1)])
        ));
        assert!(values_equal(
            &t(vec![Value::Integer(1)]),
            &t(vec![Value::Integer(1)])
        ));
        // Nested.
        assert!(values_equal(
            &l(vec![Value::Integer(1), l(vec![Value::Integer(2)])]),
            &l(vec![Value::Integer(1), l(vec![Value::Integer(2)])])
        ));
    }

    #[test]
    fn test_2335_a_list_is_never_equal_to_a_tuple() {
        // Python: `[1] == (1,)` is False. A "both are sequences" arm would be
        // wrong here, in the direction a curated table is least likely to probe.
        assert!(!values_equal(
            &l(vec![Value::Integer(1)]),
            &t(vec![Value::Integer(1)])
        ));
        assert!(!values_equal(
            &t(vec![Value::Integer(1)]),
            &l(vec![Value::Integer(1)])
        ));
        assert_eq!(
            try_compare(&l(vec![Value::Integer(1)]), &t(vec![Value::Integer(2)])),
            None,
            "cross-kind ordering is a TypeError in Python; None is what makes all four operators false"
        );
    }

    #[test]
    fn test_2335_elements_widen_through_the_scalar_arms() {
        // Recursion, not element-wise `==`: the #2243 / #2244 widening arms
        // are REACHED rather than re-implemented.
        assert!(values_equal(
            &l(vec![Value::Integer(1)]),
            &l(vec![Value::Float(1.0)])
        ));
        assert!(values_equal(
            &l(vec![Value::Bool(true)]),
            &l(vec![Value::Integer(1)])
        ));
        assert!(values_equal(
            &l(vec![Value::None]),
            &l(vec![Value::Missing])
        ));
        assert!(!values_equal(
            &l(vec![Value::Integer(1)]),
            &l(vec![Value::Float(1.5)])
        ));
    }

    #[test]
    fn test_2335_dicts_compare_by_pairs_ignoring_order() {
        let mut a = indexmap::IndexMap::new();
        a.insert("a".into(), Value::Integer(1));
        a.insert("b".into(), Value::Integer(2));
        let mut b = indexmap::IndexMap::new();
        b.insert("b".into(), Value::Integer(2));
        b.insert("a".into(), Value::Integer(1));
        assert!(values_equal(
            &Value::Object(Box::new(a.clone())),
            &Value::Object(Box::new(b))
        ));

        let mut c = indexmap::IndexMap::new();
        c.insert("a".into(), Value::Integer(1));
        assert!(!values_equal(
            &Value::Object(Box::new(a)),
            &Value::Object(Box::new(c))
        ));
    }

    #[test]
    fn test_2335_ordering_is_lexicographic() {
        assert_eq!(
            try_compare(&l(vec![Value::Integer(1)]), &l(vec![Value::Integer(2)])),
            Some(-1)
        );
        assert_eq!(
            try_compare(&l(vec![Value::Integer(2)]), &l(vec![Value::Integer(1)])),
            Some(1)
        );
        assert_eq!(
            try_compare(
                &l(vec![Value::Integer(1), Value::Integer(2)]),
                &l(vec![Value::Integer(1)])
            ),
            Some(1),
            "a prefix is smaller"
        );
        assert_eq!(
            try_compare(&l(vec![Value::Integer(1)]), &l(vec![Value::Integer(1)])),
            Some(0)
        );
    }

    #[test]
    fn test_2335_only_an_equal_pair_continues_the_walk() {
        // Python compares with `==` FIRST, so equal-but-unorderable elements
        // do not stop the walk...
        let d = Value::Object(Box::new(indexmap::IndexMap::new()));
        assert_eq!(
            try_compare(
                &l(vec![d.clone(), Value::Integer(1)]),
                &l(vec![d.clone(), Value::Integer(2)])
            ),
            Some(-1)
        );
        // ...and an UNEQUAL pair DECIDES, even when it cannot be ordered.
        // Continuing past it — which is what asking for an ordering first and
        // treating its 0 as a tie does — falls through to the length tie-break
        // and answers "greater" (3 elements beats 1), which Django does not.
        // The randomised differential caught exactly this on the first draft.
        //
        // `None`, not `Some(0)` (#2338): an incomparable element makes the
        // WHOLE comparison incomparable, so `>=` cannot read it back as a tie
        // and answer True. That is the length tie-break bug again, one operator
        // over — and it is what a plain `i32` return could not express.
        assert_eq!(
            try_compare(
                &l(vec![l(vec![]), Value::String("a".into()), d]),
                &l(vec![Value::Integer(1)])
            ),
            None
        );
    }

    #[test]
    fn test_2338_an_incomparable_pair_is_none_not_a_tie() {
        // The contract the `Option` exists for: a pair Python refuses to order
        // is `None`, so `>`, `<`, `>=` and `<=` are ALL false — which is what
        // Django answers, because Python raises `TypeError` and `{% if %}`
        // catches it. Returning 0 made `>=` and `<=` read it as "equal".
        assert_eq!(
            try_compare(&Value::String("a".into()), &Value::Integer(1)),
            None
        );
        // `None`/`Missing` too, and they are the pair most likely to be
        // mistaken for a legitimate tie: `values_equal` DOES call them equal
        // (Django resolves an absent variable to `None`, so `==` is True), but
        // Python's `None < None` still raises, so ORDERING them is `None`.
        // The two functions disagree here on purpose.
        assert_eq!(try_compare(&Value::Missing, &Value::Missing), None);
        assert_eq!(try_compare(&Value::None, &Value::None), None);
        assert_eq!(try_compare(&Value::None, &Value::Integer(1)), None);
        assert!(values_equal(&Value::Missing, &Value::Missing));
        // A dict against anything, including itself.
        let d = Value::Object(Box::new(indexmap::IndexMap::new()));
        assert_eq!(try_compare(&d, &d), None);
        // And the orderable pairs still answer, so `None` is not swallowing
        // everything.
        assert_eq!(
            try_compare(&Value::Integer(1), &Value::Integer(2)),
            Some(-1)
        );
        assert_eq!(
            try_compare(&Value::String("b".into()), &Value::String("a".into())),
            Some(1)
        );
    }
}

#[cfg(test)]
mod static_operand_tests_2660 {
    //! The NATIVE `{% static %}` node — reached only when no Python library
    //! is registered for the tag, which is exactly the state a Django-configured
    //! pytest process never has (the registered library serves it there). So
    //! the operand rule lives here, at the Rust level: an unquoted operand is
    //! a variable resolved from the context, a quoted one is the path (#2660).

    use super::*;

    fn render(src: &str, ctx: &Context) -> String {
        crate::Template::new(src).unwrap().render(ctx).unwrap()
    }

    #[test]
    fn an_unquoted_operand_is_resolved_from_the_context() {
        let mut ctx = Context::new();
        ctx.set("p".to_string(), Value::String("a.css".into()));
        assert_eq!(render("{% static p %}", &ctx), "/static/a.css");
        assert_eq!(render("{% static p|upper %}", &ctx), "/static/A.CSS");
    }

    #[test]
    fn a_quoted_operand_is_the_path_itself() {
        let mut ctx = Context::new();
        ctx.set("p".to_string(), Value::String("a.css".into()));
        assert_eq!(render("{% static 'p' %}", &ctx), "/static/p");
        assert_eq!(
            render("{% static \"img/x.png\" %}", &ctx),
            "/static/img/x.png"
        );
    }

    #[test]
    fn a_missing_variable_renders_djangos_empty_string() {
        assert_eq!(render("{% static p %}", &Context::new()), "/static/");
    }

    #[test]
    fn static_url_from_the_context_is_honoured() {
        let mut ctx = Context::new();
        ctx.set("STATIC_URL".to_string(), Value::String("/s/".into()));
        ctx.set("p".to_string(), Value::String("a.css".into()));
        assert_eq!(render("{% static p %}", &ctx), "/s/a.css");
    }
}
